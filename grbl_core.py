"""grbl_core.py — GRBL 串口控制核心层 (无GUI依赖,可独立测试)

职责:
  - 串口连接/读写线程
  - 字符计数流控协议 (RX buffer 128, 窗口上限 120)
  - 状态轮询与解析 (<Idle|WPos:...|FS:...>)
  - 实时指令 (? ! ~ 0x18 0x85)
  - 事件回调: 所有状态变化通过 on_event(type, data) 通知上层(GUI或测试)

事件类型:
  "log"      str            收发日志行
  "status"   dict           {state, wx, wy, feed, s}
  "progress" (sent, total)  发送进度
  "done"     None           文件发送完成(全部ok)
  "error"    str            error:N 或异常
  "alarm"    str            ALARM 信息
  "conn"     bool           连接状态变化
"""
import threading, time, queue, re

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    serial = None

RX_WINDOW = 120          # GRBL 接收缓冲128,留安全余量
STATUS_INTERVAL = 0.2    # 状态轮询周期(s)

RT_STATUS = b"?"
RT_HOLD   = b"!"
RT_RESUME = b"~"
RT_RESET  = b"\x18"
RT_JOG_CANCEL = b"\x85"

STATUS_RE = re.compile(r"<([^|>]+)(?:\|([^>]*))?>")


def list_ports():
    if serial is None:
        return []
    return [p.device for p in serial.tools.list_ports.comports()]


class GrblController:
    def __init__(self, on_event=None):
        self.on_event = on_event or (lambda t, d: None)
        self.ser = None
        self._alive = False
        self._lock = threading.Lock()
        # 流式发送状态
        self._lines = []            # 待发文件行(已剥离注释/空行)
        self._nsent = 0             # 已写入串口的行数
        self._nacked = 0            # 已收到ok/error的行数
        self._inflight = []         # 已发未确认的各行字节数
        self._streaming = False
        self._stream_paused = False # 我方主动停止填充(独立于GRBL Hold)
        self._cmd_q = queue.Queue() # 手动单条命令队列
        self.state = "Disconnected"
        self.last_status = {}

    # ---------------- 连接 ----------------
    def connect(self, port, baud=115200):
        if serial is None:
            raise RuntimeError("pyserial 未安装: pip install pyserial")
        self.ser = serial.Serial(port, baud, timeout=0.1)
        self._alive = True
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._poller, daemon=True).start()
        threading.Thread(target=self._writer, daemon=True).start()
        # 唤醒GRBL
        time.sleep(0.05)
        self.ser.write(b"\r\n")
        self.on_event("conn", True)
        self.on_event("log", f"[conn] {port} @ {baud}")

    def disconnect(self):
        self._alive = False
        self._streaming = False
        time.sleep(0.15)
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.ser = None
        self.state = "Disconnected"
        self.on_event("conn", False)

    # ---------------- 实时指令 ----------------
    def realtime(self, b: bytes):
        if self.ser:
            try:
                self.ser.write(b)
            except Exception as e:
                self.on_event("error", f"serial write: {e}")

    def hold(self):
        self.realtime(RT_HOLD)
        self.on_event("log", "[rt] ! (hold)")

    def resume(self):
        self.realtime(RT_RESUME)
        self.on_event("log", "[rt] ~ (resume)")

    def estop(self):
        """急停 = 软复位: 清空GRBL缓冲并停止一切运动"""
        self._streaming = False
        with self._lock:
            self._inflight.clear()
        self.realtime(RT_RESET)
        self.on_event("log", "[rt] SOFT RESET (estop)")

    def jog_cancel(self):
        self.realtime(RT_JOG_CANCEL)

    # ---------------- 单条命令(点动/置零等) ----------------
    def command(self, line: str):
        self._cmd_q.put(line.strip())

    def jog(self, dx=0, dy=0, feed=3000):
        self.command(f"$J=G91 X{dx:.3f} Y{dy:.3f} F{feed}")

    def set_zero(self):
        self.command("G92 X0 Y0")

    def home(self):
        self.command("$H")

    def unlock(self):
        self.command("$X")

    # ---------------- 文件流式发送 ----------------
    @staticmethod
    def clean_gcode(text: str):
        """剥离注释与空行,返回可发送行列表"""
        out = []
        for raw in text.splitlines():
            line = raw.split(";")[0]
            line = re.sub(r"\([^)]*\)", "", line).strip()
            if line:
                out.append(line)
        return out

    def load(self, text: str):
        self._lines = self.clean_gcode(text)
        self._nsent = 0
        self._nacked = 0
        with self._lock:
            self._inflight.clear()
        self.on_event("progress", (0, len(self._lines)))
        self.on_event("log", f"[file] {len(self._lines)} 行就绪")
        return len(self._lines)

    def start(self):
        if not self._lines:
            return
        self._nsent = 0
        self._nacked = 0
        with self._lock:
            self._inflight.clear()
        self._stream_paused = False
        self._streaming = True
        self.on_event("log", "[stream] start")

    def pause_stream(self):
        """暂停 = GRBL进给保持 + 停止继续填充"""
        self._stream_paused = True
        self.hold()

    def resume_stream(self):
        self._stream_paused = False
        self.resume()

    def stop(self):
        self.estop()
        self.on_event("progress", (0, len(self._lines)))

    @property
    def streaming(self):
        return self._streaming

    # ---------------- 内部线程 ----------------
    def _writer(self):
        """填充循环: 手动命令优先,然后按字符计数窗口填充文件行"""
        while self._alive:
            try:
                # 手动命令(也占窗口额度)
                try:
                    cmd = self._cmd_q.get_nowait()
                except queue.Empty:
                    cmd = None
                if cmd is not None:
                    self._send_line(cmd)
                    continue
                if self._streaming and not self._stream_paused and self._nsent < len(self._lines):
                    line = self._lines[self._nsent]
                    if self._window_free() >= len(line) + 1:
                        self._send_line(line)
                        self._nsent += 1
                        continue
                time.sleep(0.005)
            except Exception as e:
                self.on_event("error", f"writer: {e}")
                time.sleep(0.2)

    def _window_free(self):
        with self._lock:
            return RX_WINDOW - sum(self._inflight)

    def _send_line(self, line):
        data = (line + "\n").encode()
        with self._lock:
            self._inflight.append(len(data))
        try:
            self.ser.write(data)
            self.on_event("log", f"> {line}")
        except Exception as e:
            with self._lock:
                if self._inflight:
                    self._inflight.pop()
            self.on_event("error", f"serial write: {e}")

    def _reader(self):
        buf = b""
        while self._alive:
            try:
                chunk = self.ser.read(256)
            except Exception:
                if self._alive:
                    self.on_event("error", "串口断开")
                    self.disconnect()
                return
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self._handle_line(raw.decode(errors="replace").strip())

    def _handle_line(self, line):
        if not line:
            return
        if line == "ok" or line.startswith("error"):
            with self._lock:
                if self._inflight:
                    self._inflight.pop(0)
            if self._streaming:
                self._nacked += 1
                self.on_event("progress", (self._nacked, len(self._lines)))
                if line.startswith("error"):
                    self._stream_paused = True
                    self.hold()
                    self.on_event("error", f"{line} @ 第{self._nacked}行 — 已暂停,检查后可恢复")
                elif self._nacked >= len(self._lines):
                    self._streaming = False
                    self.on_event("done", None)
                    self.on_event("log", "[stream] 完成")
            elif line.startswith("error"):
                self.on_event("error", line)
            return
        if line.startswith("<"):
            m = STATUS_RE.match(line)
            if m:
                st = {"state": m.group(1)}
                for fld in (m.group(2) or "").split("|"):
                    if fld.startswith(("WPos:", "MPos:")):
                        xs = fld[5:].split(",")
                        st["wx"], st["wy"] = float(xs[0]), float(xs[1])
                    elif fld.startswith("FS:"):
                        fs = fld[3:].split(",")
                        st["feed"], st["s"] = float(fs[0]), float(fs[1])
                self.state = st["state"]
                self.last_status = st
                self.on_event("status", st)
            return
        if line.startswith("ALARM"):
            self._streaming = False
            self.on_event("alarm", line)
            self.on_event("log", "! " + line)
            return
        self.on_event("log", "< " + line)

    def _poller(self):
        while self._alive:
            self.realtime(RT_STATUS)
            time.sleep(STATUS_INTERVAL)

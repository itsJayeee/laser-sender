"""grbl_sim.py — 虚拟GRBL (pty伪串口)  开发/测试用,无硬件即可联调

行为模拟:
  - 每条G代码行延迟数毫秒后回 ok (M0 回 ok 后进入 Hold)
  - "?" → <State|WPos:x,y,0|FS:f,s>
  - "!" → Hold, "~" → 恢复Run/Idle, 0x18 → 复位问候语
  - $H / $X / $J= 正常应答
用法: python grbl_sim.py  → 打印伪串口路径,发送器连它 (仅Linux/Mac)
"""
import os, pty, threading, time, re, sys, tty


class GrblSim:
    def __init__(self, verbose=False):
        self.master, self.slave = pty.openpty()
        self.port = os.ttyname(self.slave)
        # 关键: 关闭伪终端回显/行规程处理, 否则sim写出的数据会被pty
        # 回显回来, 被自己当成输入行"执行"(真实串口不会回显)。
        tty.setraw(self.master)
        tty.setraw(self.slave)
        self.verbose = verbose
        self.state = "Idle"
        self.x = self.y = 0.0
        self.feed = self.s = 0
        self.pending = []          # (line, due_time)
        self.processed = []        # 已ok的行(测试断言用)
        self.hold_after_m0 = False
        self._alive = True
        self._buf = b""
        threading.Thread(target=self._loop, daemon=True).start()

    def _w(self, s):
        os.write(self.master, s.encode() if isinstance(s, str) else s)

    def _status(self):
        self._w(f"<{self.state}|WPos:{self.x:.3f},{self.y:.3f},0.000|FS:{self.feed},{self.s}>\r\n")

    def _loop(self):
        self._w("\r\nGrbl 1.1h ['$' for help]\r\n")
        while self._alive:
            # 读入
            try:
                import select
                r, _, _ = select.select([self.master], [], [], 0.005)
                if r:
                    self._buf += os.read(self.master, 256)
            except OSError:
                return
            # 实时单字节(可出现在任意位置,逐个剥离并立即生效)
            for rt in (b"?", b"!", b"~", b"\x18", b"\x85"):
                while rt in self._buf:
                    i = self._buf.find(rt)
                    self._buf = self._buf[:i] + self._buf[i + 1:]
                    self._realtime(rt)
            # 整行
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                t = line.decode(errors="replace").strip()
                if t:
                    self._enqueue(t)
            # 处理到期行
            now = time.time()
            while self.pending and self.pending[0][1] <= now and self.state in ("Idle", "Run", "Jog"):
                line, _ = self.pending.pop(0)
                self._exec(line)
            if not self.pending and self.state == "Run":
                self.state = "Idle"

    def _realtime(self, rt):
        if rt == b"?":
            self._status()
        elif rt == b"!":
            self.state = "Hold:0"
        elif rt == b"~":
            if self.state.startswith("Hold"):
                self.state = "Run" if self.pending else "Idle"
        elif rt == b"\x18":
            self.pending.clear()
            self.state = "Idle"
            self._w("\r\nGrbl 1.1h ['$' for help]\r\n")

    def _enqueue(self, line):
        # 模拟执行耗时: 2~6ms/行
        self.pending.append((line, time.time() + 0.002 + 0.004 * (len(line) % 2)))
        if self.state == "Idle":
            self.state = "Run"

    def _exec(self, line):
        u = line.upper()
        m = re.search(r"X(-?[\d.]+)", u)
        if m:
            self.x = self.x + float(m.group(1)) if "G91" in u else float(m.group(1))
        m = re.search(r"Y(-?[\d.]+)", u)
        if m:
            self.y = self.y + float(m.group(1)) if "G91" in u else float(m.group(1))
        m = re.search(r"F([\d.]+)", u)
        if m:
            self.feed = int(float(m.group(1)))
        m = re.search(r"S([\d.]+)", u)
        if m:
            self.s = int(float(m.group(1)))
        if u == "$H":
            self.x = self.y = 0.0
        self.processed.append(line)
        self._w("ok\r\n")
        if u.startswith("M0"):
            self.state = "Hold:0"

    def close(self):
        self._alive = False
        try:
            os.close(self.master)
        except OSError:
            pass


if __name__ == "__main__":
    sim = GrblSim(verbose=True)
    print("虚拟GRBL已启动,伪串口:", sim.port)
    print("在发送器里连接该端口即可联调 (Ctrl-C 退出)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        sim.close()

"""grbl_sender.py — GRBL 直连发送器 GUI (tkinter)
配套 laser-gcode-generator: 载入.nc → 直接串口发送,含点动/置零/暂停换工具/急停。
运行: python grbl_sender.py     依赖: pip install pyserial
"""
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import queue, os, sys
import grbl_core as gc

BAUDS = [115200, 250000, 57600, 9600]
JOG_STEPS = [0.1, 1, 10, 50]

IS_MAC = sys.platform == "darwin"
# macOS 的等宽字体是 Menlo; 其它平台退回通用等宽
MONO = "Menlo" if IS_MAC else "TkFixedFont"
# 空字符串族 = 系统默认无衬线, 各平台自适应
UI = ""
ESTOP_RED = "#c62828"      # 醒目红
ESTOP_RED_OFF = "#e0aeae"  # 断开时的灰粉(禁用态)


class App:
    def __init__(self, root):
        self.root = root
        root.title("Laser Sender — GRBL 直连发送器 v0.1.1")
        root.geometry("900x680")
        root.minsize(820, 600)   # 防止 Aqua 下原生控件更高导致底部裁切
        self.ctl = gc.GrblController(on_event=self._event)
        self.evq = queue.Queue()
        self.total_lines = 0
        self._build()
        self._refresh_ports()
        root.after(50, self._pump)
        root.protocol("WM_DELETE_WINDOW", self._quit)

    # ---------------- UI ----------------
    def _build(self):
        top = ttk.Frame(self.root, padding=6); top.pack(fill="x")
        ttk.Label(top, text="串口").pack(side="left")
        # 可编辑(非 readonly): 真机从下拉选 /dev/tty.usbserial-*, 仿真联调时
        # 手动粘贴 grbl_sim 打印的伪串口路径(pty 不会被 list_ports 枚举到)。
        self.port_cb = ttk.Combobox(top, width=22); self.port_cb.pack(side="left", padx=4)
        ttk.Button(top, text="刷新", command=self._refresh_ports, width=5).pack(side="left")
        ttk.Label(top, text="波特率").pack(side="left", padx=(10, 0))
        self.baud_cb = ttk.Combobox(top, width=8, values=BAUDS, state="readonly"); self.baud_cb.set(115200)
        self.baud_cb.pack(side="left", padx=4)
        self.conn_btn = ttk.Button(top, text="连接", command=self._toggle_conn, width=8)
        self.conn_btn.pack(side="left", padx=8)
        self.state_lbl = tk.Label(top, text="未连接", width=12, bg="#dddddd", fg="#000000",
                                  font=(UI, 12, "bold"), relief="groove", bd=1, padx=4, pady=2)
        self.state_lbl.pack(side="left", padx=8)
        # 坐标用等宽, 数字跳动时不抖
        self.pos_lbl = tk.Label(top, text="X   0.000  Y   0.000   S0 F0", font=(MONO, 11))
        self.pos_lbl.pack(side="left", padx=8)

        # 文件与发送
        f = ttk.LabelFrame(self.root, text="文件与发送", padding=6); f.pack(fill="x", padx=6, pady=4)
        r1 = ttk.Frame(f); r1.pack(fill="x")
        ttk.Button(r1, text="载入 G-code…", command=self._load).pack(side="left")
        self.file_lbl = ttk.Label(r1, text="(未载入)"); self.file_lbl.pack(side="left", padx=8)
        r2 = ttk.Frame(f); r2.pack(fill="x", pady=4)
        self.start_btn = ttk.Button(r2, text="▶ 开始发送", command=self._start, state="disabled"); self.start_btn.pack(side="left")
        self.pause_btn = ttk.Button(r2, text="⏸ 暂停 (!)", command=self._pause, state="disabled"); self.pause_btn.pack(side="left", padx=4)
        self.resume_btn = ttk.Button(r2, text="⏵ 恢复 (~)", command=self._resume, state="disabled"); self.resume_btn.pack(side="left", padx=4)
        # 急停必须醒目。Aqua 下原生 tk.Button 会忽略 bg/fg(画成灰色系统按钮),
        # 所以用 Label 自绘成红色大按钮(Label 在所有平台都认 bg), 手动绑定点击与按压反馈。
        self._estop_on = False
        self.stop_btn = tk.Label(r2, text="■ 急停", bg=ESTOP_RED_OFF, fg="#ffffff",
                                 font=(UI, 13, "bold"), width=10, padx=10, pady=6,
                                 relief="raised", bd=3, cursor="arrow")
        self.stop_btn.pack(side="left", padx=14)
        self.stop_btn.bind("<ButtonPress-1>", self._estop_press)
        self.stop_btn.bind("<ButtonRelease-1>", self._estop_release)
        self.m0_lbl = tk.Label(r2, text="", fg="#b26a00", font=(UI, 11, "bold")); self.m0_lbl.pack(side="left", padx=8)
        self.pbar = ttk.Progressbar(f, maximum=100); self.pbar.pack(fill="x", pady=2)
        self.prog_lbl = ttk.Label(f, text="0 / 0"); self.prog_lbl.pack(anchor="e")

        mid = ttk.Frame(self.root); mid.pack(fill="both", expand=True, padx=6)
        # 点动面板
        jp = ttk.LabelFrame(mid, text="点动 / 机器", padding=6); jp.pack(side="left", fill="y", padx=(0, 4))
        grid = ttk.Frame(jp); grid.pack()
        mk = lambda t, dx, dy, r, c: ttk.Button(grid, text=t, width=4,
              command=lambda: self.ctl.jog(dx * self._step(), dy * self._step())).grid(row=r, column=c, padx=2, pady=2)
        mk("↖", -1, 1, 0, 0); mk("↑", 0, 1, 0, 1); mk("↗", 1, 1, 0, 2)
        mk("←", -1, 0, 1, 0); ttk.Button(grid, text="✛", width=4, command=self.ctl.jog_cancel).grid(row=1, column=1)
        mk("→", 1, 0, 1, 2)
        mk("↙", -1, -1, 2, 0); mk("↓", 0, -1, 2, 1); mk("↘", 1, -1, 2, 2)
        sr = ttk.Frame(jp); sr.pack(pady=4)
        ttk.Label(sr, text="步距mm").pack(side="left")
        self.step_cb = ttk.Combobox(sr, width=5, values=JOG_STEPS, state="readonly"); self.step_cb.set(10)
        self.step_cb.pack(side="left", padx=4)
        for txt, cmd in (("置零 G92", self.ctl.set_zero), ("回零 $H", self.ctl.home), ("解锁 $X", self.ctl.unlock)):
            ttk.Button(jp, text=txt, command=cmd).pack(fill="x", pady=2)

        # 控制台
        cp = ttk.LabelFrame(mid, text="控制台", padding=4); cp.pack(side="left", fill="both", expand=True)
        self.console = scrolledtext.ScrolledText(cp, height=16, state="disabled", font=(MONO, 11))
        self.console.pack(fill="both", expand=True)
        cr = ttk.Frame(cp); cr.pack(fill="x", pady=2)
        self.cmd_entry = ttk.Entry(cr); self.cmd_entry.pack(side="left", fill="x", expand=True)
        self.cmd_entry.bind("<Return>", lambda e: self._manual())
        ttk.Button(cr, text="发送", command=self._manual, width=6).pack(side="left", padx=4)

    def _step(self):
        try:
            return float(self.step_cb.get())
        except ValueError:
            return 1.0

    # ---------------- 动作 ----------------
    def _refresh_ports(self):
        ports = gc.list_ports()
        self.port_cb["values"] = ports
        if "COM5" in ports:
            self.port_cb.set("COM5")
        elif ports:
            self.port_cb.set(ports[0])

    def _toggle_conn(self):
        if self.ctl.ser:
            self.ctl.disconnect(); return
        port = self.port_cb.get()
        if not port:
            messagebox.showwarning("提示", "未选择串口"); return
        try:
            self.ctl.connect(port, int(self.baud_cb.get()))
        except Exception as e:
            messagebox.showerror("连接失败", str(e))

    def _load(self):
        path = filedialog.askopenfilename(filetypes=[("G-code", "*.nc *.gcode *.txt"), ("All", "*.*")])
        if not path:
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            n = self.ctl.load(fh.read())
        self.total_lines = n
        self.file_lbl.config(text=f"{os.path.basename(path)}  ({n} 行)")
        if self.ctl.ser:
            self.start_btn.config(state="normal")

    def _start(self):
        if self.ctl.state.startswith("Alarm"):
            messagebox.showwarning("Alarm", "机器处于报警状态,先点「解锁 $X」"); return
        self.m0_lbl.config(text="")
        self.ctl.start()
        # 发送中: 允许暂停/恢复(含 M0 换工具恢复), 禁用开始防止重复启动
        self.start_btn.config(state="disabled")
        self.pause_btn.config(state="normal"); self.resume_btn.config(state="normal")

    def _pause(self): self.ctl.pause_stream()
    def _resume(self): self.ctl.resume_stream(); self.m0_lbl.config(text="")

    def _stop(self):
        if not self._estop_on:
            return
        if messagebox.askyesno("急停", "软复位将立即停止一切运动并清空缓冲,确认?"):
            self.ctl.stop()
            self._idle_buttons()

    def _idle_buttons(self):
        """回到"未发送"按钮态: 可重新开始, 暂停/恢复禁用, 清 M0 提示"""
        self.m0_lbl.config(text="")
        self.pause_btn.config(state="disabled"); self.resume_btn.config(state="disabled")
        if self.ctl.ser and self.total_lines:
            self.start_btn.config(state="normal")

    # 急停 Label 按钮的点击与按压反馈
    def _estop_press(self, _e):
        if self._estop_on:
            self.stop_btn.config(relief="sunken")

    def _estop_release(self, _e):
        if self._estop_on:
            self.stop_btn.config(relief="raised")
            self._stop()

    def _set_estop(self, enabled):
        self._estop_on = enabled
        self.stop_btn.config(bg=ESTOP_RED if enabled else ESTOP_RED_OFF,
                             cursor="hand2" if enabled else "arrow")

    def _manual(self):
        c = self.cmd_entry.get().strip()
        if c:
            self.ctl.command(c); self.cmd_entry.delete(0, "end")

    def _quit(self):
        self.ctl.disconnect(); self.root.destroy()

    # ---------------- 事件泵 ----------------
    def _event(self, t, d):
        self.evq.put((t, d))

    def _pump(self):
        try:
            while True:
                t, d = self.evq.get_nowait()
                self._apply(t, d)
        except queue.Empty:
            pass
        self.root.after(50, self._pump)

    def _apply(self, t, d):
        if t == "log":
            self._log(d)
        elif t == "status":
            st = d.get("state", "?")
            colors = {"Idle": "#a5d6a7", "Run": "#90caf9", "Jog": "#90caf9",
                      "Hold": "#ffe082", "Alarm": "#ef9a9a", "Home": "#b39ddb"}
            base = st.split(":")[0]
            self.state_lbl.config(text=st, bg=colors.get(base, "#ddd"))
            self.pos_lbl.config(text=f"X {d.get('wx',0):.3f}  Y {d.get('wy',0):.3f}   S{int(d.get('s',0))} F{int(d.get('feed',0))}")
            if base == "Hold" and self.ctl.streaming:
                self.m0_lbl.config(text="⚠ 暂停中 — 若为 M0 换工具,换好后点「恢复」继续")
        elif t == "progress":
            sent, total = d
            self.pbar["maximum"] = max(1, total); self.pbar["value"] = sent
            self.prog_lbl.config(text=f"{sent} / {total}")
        elif t == "done":
            self._idle_buttons()
            messagebox.showinfo("完成", "文件发送完成")
        elif t == "error":
            self._log("!! " + str(d))
        elif t == "alarm":
            self._log("!! " + str(d))
            messagebox.showwarning("ALARM", f"{d}\n\n排除原因后点「解锁 $X」")
        elif t == "conn":
            ok = bool(d)
            self.conn_btn.config(text="断开" if ok else "连接")
            self._set_estop(ok)
            if ok and self.total_lines:
                self.start_btn.config(state="normal")
            if not ok:
                self.state_lbl.config(text="未连接", bg="#dddddd")
                self.m0_lbl.config(text="")
                for b in (self.start_btn, self.pause_btn, self.resume_btn):
                    b.config(state="disabled")

    def _log(self, s):
        self.console.config(state="normal")
        self.console.insert("end", s + "\n")
        if float(self.console.index("end")) > 800:
            self.console.delete("1.0", "200.0")
        self.console.see("end")
        self.console.config(state="disabled")


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()

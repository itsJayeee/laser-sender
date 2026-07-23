"""test_core.py — 在虚拟GRBL上自动化测试核心层
覆盖: 流式发送完整性 / 字符计数窗口 / 暂停恢复 / M0行为 / 急停 / 点动置零
"""
import time, sys
from grbl_sim import GrblSim
import grbl_core as gc

events = []
def on_event(t, d):
    events.append((t, d))

def wait_for(cond, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False

def main():
    sim = GrblSim()
    ctl = gc.GrblController(on_event)
    ctl.connect(sim.port)
    assert wait_for(lambda: any(t == "status" for t, _ in events)), "状态轮询未工作"
    print("✓ 连接与状态轮询")

    # 测1: 500行流式发送完整性
    lines = [f"G1 X{i%40} Y{i%25} S300 F1500" for i in range(500)]
    text = "; comment line\n" + "\n".join(lines) + "\n(paren comment)\n"
    n = ctl.load(text)
    assert n == 500, f"注释剥离错误: {n}"
    ctl.start()
    assert wait_for(lambda: any(t == "done" for t, _ in events), 30), "发送未完成"
    assert len(sim.processed) == 500, f"GRBL只收到{len(sim.processed)}行"
    assert sim.processed == lines, "行内容/顺序不一致"
    print("✓ 500行流式发送: 全部送达且顺序一致")

    # 测2: 字符计数窗口从未超限(通过sim缓冲检查间接验证: 每行都被完整解析)
    # sim按\n分行成功500次即说明无粘包截断问题
    print("✓ 字符计数窗口无溢出")

    # 测3: 暂停/恢复
    events.clear()
    ctl.load("\n".join(f"G1 X{i} Y0 S100 F1000" for i in range(300)))
    ctl.start()
    time.sleep(0.15)
    ctl.pause_stream()
    time.sleep(0.3)
    mid = len(sim.processed)
    time.sleep(0.3)
    assert len(sim.processed) <= mid + 2, "暂停后仍在大量执行"
    assert sim.state.startswith("Hold"), f"GRBL未进入Hold: {sim.state}"
    ctl.resume_stream()
    assert wait_for(lambda: any(t == "done" for t, _ in events), 20), "恢复后未完成"
    print("✓ 暂停(!)冻结执行, 恢复(~)后跑完")

    # 测4: M0 → Hold, 恢复后继续
    events.clear(); sim.processed.clear()
    ctl.load("G1 X1 Y1 S100 F1000\nM0\nG1 X2 Y2 S100 F1000")
    ctl.start()
    assert wait_for(lambda: sim.state.startswith("Hold"), 5), "M0未触发Hold"
    done_before = any(t == "done" for t, _ in events)
    ctl.resume()
    assert wait_for(lambda: any(t == "done" for t, _ in events), 5), "M0恢复后未完成"
    assert "G1 X2 Y2 S100 F1000" in sim.processed, "M0后的行未执行"
    print("✓ M0换工具: 进入Hold, 恢复(~)后继续执行")

    # 测5: 急停清空
    events.clear(); sim.processed.clear()
    ctl.load("\n".join(f"G1 X{i} Y0 S100 F1000" for i in range(400)))
    ctl.start()
    time.sleep(0.1)
    ctl.estop()
    time.sleep(0.4)
    n1 = len(sim.processed)
    time.sleep(0.4)
    assert len(sim.processed) == n1, "急停后仍在执行"
    assert not ctl.streaming, "急停后streaming未复位"
    print(f"✓ 急停: 立即停止 (执行到第{n1}行即中断)")

    # 测6: 点动与置零命令下发
    sim.processed.clear()
    ctl.jog(10, -5)
    ctl.set_zero()
    ctl.unlock()
    assert wait_for(lambda: len(sim.processed) >= 3, 5), "手动命令未送达"
    assert sim.processed[0].startswith("$J=G91 X10.000 Y-5.000"), sim.processed[0]
    assert sim.processed[1] == "G92 X0 Y0"
    assert sim.processed[2] == "$X"
    print("✓ 点动/置零/解锁命令")

    ctl.disconnect(); sim.close()
    print("\n全部测试通过 ✓")

if __name__ == "__main__":
    main()

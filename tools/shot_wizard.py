"""开发用：截取安装向导的指定步骤（含落点展开态）。"""
import sys
import time

sys.path.insert(0, "G:/200_WorkFiles/AI_WorkSpace/workbuddy/VPN_Tool/EdgeCat/EdgeCat-v1.0.0/dist/client")
sys.path.insert(0, "G:/200_WorkFiles/AI_WorkSpace/workbuddy/VPN_Tool/EdgeCat/tools")

import ecat_gui  # noqa: E402
import gui_shot  # noqa: E402

step = int(sys.argv[1])
out = sys.argv[2]
expand = len(sys.argv) > 3 and sys.argv[3] == "landing"

app = ecat_gui.App()
app.after(350, lambda: app.show("wizard"))


def goto() -> None:
    w = app.pages["wizard"]
    w._goto(step)
    if expand and step == 4:
        w.landing_seg.set("render")


app.after(750, goto)


def capture() -> None:
    try:
        app.lift()
        app.attributes("-topmost", True)
        app.update()
        time.sleep(0.5)
        app.update()
        print(gui_shot.grab_window(app.winfo_id(), out))
    except Exception as exc:  # noqa: BLE001
        print("失败:", exc)
    app.destroy()


app.after(2400, capture)
app.mainloop()

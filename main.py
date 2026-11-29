import sys  # 判断 windows 还是 linux
import os  # 判断有没有图形界面（SSH 连板子时没有 DISPLAY）
import time  # 心跳计时、按键节奏
import cv2  # 画框和显示

from config.config import (
    CAMERA,
    BOMB_ID,
    TARGET_ID,
    ZONE_ID,  # 相机参数 + 三套颜色编号
    TARGET_HSV,
    ZONE_HSV,  # 救援锥体、安置区小球阈值
    TARGET_ROI,
    ZONE_ROI,  # 救援区、安置区的固定检测范围
    ARM,
)  # 单颗判定参数：稳定帧数、中线容差、消失帧数
from capture.camera import Camera  # 相机模块，负责打开相机、取帧
from recognize.qr import QrReader  # 二维码
from recognize.color import ColorFinder  # 找颜色
from link.serial import Tx  # 串口收发

HEADLESS = sys.platform.startswith("linux") and os.environ.get("DISPLAY") is None
IDX = CAMERA["index_win"] if sys.platform.startswith("win") else CAMERA["index_linux"]

MODE_CLOSED = 0  # 循迹/发车，闭眼，只发 R
MODE_BOMB = 1  # 防爆区：由 main_arm.py 负责，本文件收到就忽略
MODE_P4 = 2  # 转盘：车不动，判离镜头最近的锥体，是/不是目标发 G,1/G,0
MODE_P5 = 3  # 安置区：单颗判球，是/不是目标发 G,1/G,0，报“是”后锁存

# 画面上的文字用英文，Hershey 字体显示不了中文
COLOR_EN = {
    "红": "red",
    "黄": "yel",
    "绿": "grn",
    "浅蓝": "lblue",
    "深蓝": "dblue",
    "蓝": "blue",
    "黑": "blk",
}
GREEN = (0, 255, 0)  # 是目标，可抓
RED = (0, 0, 255)  # 不是目标


def find_candidates(finder, frame, names, roi=None):
    """扫一组颜色，返回去重后的 [(颜色, cx, cy, r), ...]，半径从大到小"""
    groups = finder.find_many(frame, list(names), roi=roi)
    cands = []
    for name, hits in groups.items():
        for cx, cy, r, _ in hits:
            cands.append((name, cx, cy, r))
    cands.sort(key=lambda t: t[3], reverse=True)  # 半径大的优先
    keep = []
    for name, cx, cy, r in cands:
        dup = False
        for k in keep:  # 圆心落在已保留的圆里，判为同一颗（深蓝暗面也会被黑色同时圈住）
            if abs(k[1] - cx) < r and abs(k[2] - cy) < r:
                dup = True
                break
        if not dup:
            keep.append((name, cx, cy, r))
    return keep


def pick_center(cands, width):
    """单颗作业：优先画面中线附近、半径最大的那颗，没有就退回全画面最大"""
    if not cands:
        return None
    near = [c for c in cands if abs(c[1] - width / 2.0) <= width * ARM["center_tol"]]
    return max(near or cands, key=lambda t: t[3])


def same_cone(a, b):
    """两次检测是不是同一颗：颜色相同、圆心和半径没大幅跳动"""
    return (
        a is not None
        and b is not None
        and a[0] == b[0]
        and abs(a[1] - b[1]) <= ARM["stable_px"]
        and abs(a[2] - b[2]) <= ARM["stable_px"]
        and abs(a[3] - b[3]) <= ARM["stable_r"]
    )


def main():
    qr = QrReader()
    target_finder = ColorFinder(TARGET_HSV, allow_tall=True)  # 转盘救援目标：锥体细高，放宽实心度
    zone_finder = ColorFinder(ZONE_HSV)  # 安置区小球颜色
    tx = Tx().open()

    ids = [None, None, None]  # 二维码三位：0排爆 1救援 2安置
    colors = [None, None, None]  # 三位对应的颜色名
    mode = MODE_CLOSED  # 由电控下发切换
    last_data = time.time()  # 上次发出周期报文的时刻

    # p4：转盘只看最近一颗，answer/last_name 用来避免同一颗重复报
    p4 = {"answer": None, "last_name": None, "done": False}
    # p5：单颗判球，stable 累计稳定帧数，miss 累计看不到的帧数，done 后不再观察
    p5 = {
        "color": None,
        "cx": None,
        "cy": None,
        "rad": 0,
        "stable": 0,
        "miss": 0,
        "answer": None,
        "last": None,
        "done": False,
    }

    def reset_p4():
        p4.update(answer=None, last_name=None, done=False)

    def reset_p5():
        p5.update(
            color=None,
            cx=None,
            cy=None,
            rad=0,
            stable=0,
            miss=0,
            answer=None,
            last=None,
            done=False,
        )

    try:
        with Camera(
            index=IDX,
            width=CAMERA["width"],
            height=CAMERA["height"],
            fps=CAMERA["fps"],
            warmup=CAMERA["warmup"],
            auto_exposure=CAMERA["auto_exposure"],
            exposure=CAMERA["exposure"],
            auto_wb=CAMERA["auto_wb"],
        ) as cam:
            while True:
                frame = cam.read()  # 取一帧
                if frame is None:  # 没取到就回头再取
                    continue

                # 先看电控有没有下发阶段切换：M,0/1/2/3
                cmd = tx.read_cmd()
                if cmd is not None and cmd.startswith("M,"):
                    try:
                        new_mode = int(cmd.split(",")[1])
                    except (ValueError, IndexError):
                        new_mode = mode
                    if new_mode == MODE_BOMB:
                        print("M,1 属于防爆区，请运行 main_arm.py；本程序忽略")
                    elif new_mode in (MODE_CLOSED, MODE_P4, MODE_P5) and new_mode != mode:
                        mode = new_mode
                        reset_p4()  # 换阶段，判据全部重来
                        reset_p5()
                        print(f"切换阶段 -> {mode}")

                # 二维码只在发车前（MODE_CLOSED）扫，锁定后不再解码，省 CPU
                if ids[0] is None:
                    if mode == MODE_CLOSED:
                        code = qr.feed(frame)
                        if code is not None:
                            ids = [int(code[0]), int(code[1]), int(code[2])]
                            colors = [BOMB_ID[ids[0]], TARGET_ID[ids[1]], ZONE_ID[ids[2]]]
                            tx.send_now(f"T,{ids[0]},{ids[1]},{ids[2]}")
                            print(f"锁定 {code} -> 排爆{colors[0]} 救援{colors[1]} 安置{colors[2]}")

                elif mode == MODE_P4:
                    # 转盘：车不动，只看离镜头最近（画面里最大）的那颗锥体
                    w = CAMERA["width"]
                    cands = find_candidates(target_finder, frame, TARGET_HSV.keys(), TARGET_ROI)
                    cone = cands[0] if cands else None
                    if cone is not None and not p4["done"]:
                        name, cx, cy, r = cone
                        ok = name == colors[1]
                        # 换了一颗（颜色变了）才再报，避免转盘转动时每帧刷串口
                        if name != p4["last_name"] or ok != p4["answer"]:
                            tx.send_now("G,1" if ok else "G,0")
                            p4["answer"] = ok
                            p4["last_name"] = name
                            if ok:
                                p4["done"] = True
                                print(f"救援区最近的是{name}，是目标 -> 发 G,1")
                            else:
                                print(f"救援区最近的是{name}，不是目标 -> 发 G,0")
                    if not HEADLESS:
                        if cone is not None:
                            name, cx, cy, r = cone
                            ok = name == colors[1]
                            cv2.circle(frame, (cx, cy), r, GREEN if ok else RED, 2)
                            cv2.putText(
                                frame,
                                f"{COLOR_EN.get(name, name)} {'OK' if ok else 'NO'}",
                                (max(0, cx - r), max(20, cy - r - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.7,
                                GREEN if ok else RED,
                                2,
                            )
                        cv2.putText(
                            frame,
                            f"p4 tgt:{COLOR_EN.get(colors[1], colors[1])} done:{p4['done']}",
                            (20, 40),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.8,
                            GREEN,
                            2,
                        )

                elif mode == MODE_P5:
                    # 安置区：一次只判一颗，稳定后报；报“是”后锁存，后面不再观察
                    w = CAMERA["width"]
                    cands = find_candidates(zone_finder, frame, ZONE_ID.values(), ZONE_ROI)
                    ball = pick_center(cands, w)
                    if ball is None:
                        p5["miss"] += 1
                        if p5["miss"] >= ARM["clear_frames"]:  # 球离开视野，允许下一颗重新判
                            p5["color"] = None
                            p5["stable"] = 0
                            p5["last"] = None
                    elif not p5["done"]:
                        p5["miss"] = 0
                        name, cx, cy, r = ball
                        if (
                            p5["color"] == name
                            and p5["cx"] is not None
                            and abs(cx - p5["cx"]) <= ARM["stable_px"]
                            and abs(cy - p5["cy"]) <= ARM["stable_px"]
                            and abs(r - p5["rad"]) <= ARM["stable_r"]
                        ):
                            p5["stable"] += 1
                        else:
                            p5["stable"] = 1
                        p5["color"] = name
                        p5["cx"], p5["cy"], p5["rad"] = cx, cy, r
                        if p5["stable"] >= ARM["stable_frames"]:
                            ok = name == colors[2]
                            # 每一颗只报一次；换球或结果变了才再报
                            if ok != p5["answer"] or not same_cone(p5["last"], ball):
                                tx.send_now("G,1" if ok else "G,0")
                                p5["answer"] = ok
                                p5["last"] = ball
                                if ok:
                                    p5["done"] = True
                                    print(f"安置区{name}是目标 -> 发 G,1，后面不再观察")
                                else:
                                    print(f"安置区{name}不是目标 -> 发 G,0")
                    if not HEADLESS:
                        if ball is not None:
                            name, cx, cy, r = ball
                            ok = name == colors[2]
                            cv2.circle(frame, (cx, cy), r, GREEN if ok else RED, 2)
                            cv2.putText(
                                frame,
                                COLOR_EN.get(name, name),
                                (max(0, cx - r), max(20, cy - r - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.7,
                                GREEN if ok else RED,
                                2,
                            )
                        cv2.putText(
                            frame,
                            f"p5 tgt:{COLOR_EN.get(colors[2], colors[2])} "
                            f"st:{p5['stable']} done:{p5['done']}",
                            (20, 40),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.8,
                            GREEN,
                            2,
                        )

                # R 兜底：超过 200ms 没有真的发出周期报文才补一条
                if time.time() - last_data > 0.2:
                    if tx.send("R"):
                        last_data = time.time()

                if HEADLESS:
                    continue
                cv2.imshow("vision", frame)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
    finally:
        tx.close()
        if not HEADLESS:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()

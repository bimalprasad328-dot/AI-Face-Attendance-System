# Face detection data collection script
import argparse
import os
import re
import sqlite3
import sys

import cv2

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "faceattend.db")
DATASET_DIR = os.path.join(BASE_DIR, "dataset")


def sanitize_folder_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (value or "").strip()).strip("._")
    return cleaned or "student"


def resolve_student(name_arg: str | None, reg_no_arg: str | None) -> tuple[str, str]:
    """Resolve (display_name, folder_key) from CLI args, SQLite, or students.csv."""
    if reg_no_arg:
        display_name = (name_arg or reg_no_arg).strip()
        return display_name, sanitize_folder_name(reg_no_arg)

    if name_arg:
        display_name = name_arg.strip()
        return display_name, sanitize_folder_name(display_name)

    if os.path.exists(DB_PATH):
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute(
            "SELECT name, reg_no FROM students ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if row:
            display_name = (row[0] or row[1]).strip()
            folder_key = sanitize_folder_name(row[1] or display_name)
            return display_name, folder_key

    csv_path = os.path.join(BASE_DIR, "students.csv")
    if os.path.exists(csv_path):
        import pandas as pd

        df = pd.read_csv(csv_path)
        if not df.empty:
            display_name = str(df.iloc[-1]["Name"]).strip()
            reg_no = str(df.iloc[-1]["RegNo"]).strip() if "RegNo" in df.columns else ""
            return display_name, sanitize_folder_name(reg_no or display_name)

    raise RuntimeError("No student specified and no student records found.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture face samples for a student.")
    parser.add_argument("--name", help="Student display name")
    parser.add_argument("--reg-no", help="Student registration number")
    parser.add_argument("--count", type=int, default=50, help="Number of samples to capture")
    parser.add_argument(
        "--recapture",
        action="store_true",
        help="Clear existing images in the student's dataset folder before capturing",
    )
    args = parser.parse_args()

    try:
        display_name, folder_key = resolve_student(args.name, args.reg_no)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1

    save_path = os.path.join(DATASET_DIR, folder_key)
    os.makedirs(save_path, exist_ok=True)

    if args.recapture:
        for fname in os.listdir(save_path):
            if fname.lower().endswith((".jpg", ".jpeg", ".png")):
                try:
                    os.remove(os.path.join(save_path, fname))
                except OSError:
                    pass

    cam = cv2.VideoCapture(0, cv2.CAP_DSHOW)
    if not cam.isOpened():
        cam = cv2.VideoCapture(0)
    if not cam.isOpened():
        print("ERROR: Could not access camera device.")
        return 1

    face_detector = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )

    window_title = f"Face Collection ({display_name}) - Press Q to quit"
    count = 0
    target_count = max(1, args.count)
    print(f"Capturing {target_count} face samples for: {display_name} -> {save_path}")

    try:
        while count < target_count:
            ret, frame = cam.read()
            if not ret or frame is None:
                break

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = face_detector.detectMultiScale(gray, 1.3, 5, minSize=(60, 60))
            frame_h, frame_w = frame.shape[:2]

            for (x, y, w, h) in faces:
                if count >= target_count:
                    break
                count += 1
                # Include 25% margin around the face so dlib's HOG/CNN detector reliably finds it during encoding
                pad_x = int(w * 0.25)
                pad_y = int(h * 0.25)
                x1 = max(0, x - pad_x)
                y1 = max(0, y - pad_y)
                x2 = min(frame_w, x + w + pad_x)
                y2 = min(frame_h, y + h + pad_y)

                face_crop = frame[y1:y2, x1:x2]
                cv2.imwrite(os.path.join(save_path, f"{count}.jpg"), face_crop)

                cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
                cv2.putText(
                    frame,
                    f"{display_name}: {count}/{target_count}",
                    (x, max(20, y - 10)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (0, 255, 0),
                    2,
                )

            cv2.imshow(window_title, frame)
            key = cv2.waitKey(1) & 0xFF
            if key == ord("q"):
                break
            if cv2.getWindowProperty(window_title, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        cam.release()
        cv2.destroyAllWindows()

    print(f"Done! {count} images saved to {save_path}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

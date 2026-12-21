"""Write icon.ico (the executable's icon) next to this script, from the tray's drawing."""

from pathlib import Path

from better_drops_miner.tray import make_icon

SIZES = [16, 24, 32, 48, 64, 128, 256]

if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "icon.ico"
    make_icon("pickaxe", 256).save(target, sizes=[(size, size) for size in SIZES])
    print(f"Wrote {target}")

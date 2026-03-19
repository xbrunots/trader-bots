from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path


ACTIVE_PROFILE = Path(
    r"C:\Users\xbrun\AppData\Roaming\Nelogica\Profit\Profile\c0bce3afa22d9c0ecafdc79892ed81c2"
)
SOURCE_FILE = Path(r"S:\jocksoft\profit\superdom_profit_internal.txt")
TARGET_NAME = "JOCK_SUPERDOM_SCALP"


@dataclass(slots=True)
class SyncResult:
    strategy_src: Path
    sent_src: Path
    strategy_stg_exists: bool
    sent_stg_exists: bool


def sync_superdom_source() -> SyncResult:
    strategy_dir = ACTIVE_PROFILE / "Strategy"
    sent_dir = ACTIVE_PROFILE / "Sent"

    strategy_dir.mkdir(parents=True, exist_ok=True)
    sent_dir.mkdir(parents=True, exist_ok=True)

    strategy_src = strategy_dir / f"{TARGET_NAME}.src"
    sent_src = sent_dir / f"{TARGET_NAME}.src.sent"

    shutil.copyfile(SOURCE_FILE, strategy_src)
    shutil.copyfile(SOURCE_FILE, sent_src)

    strategy_stg = strategy_dir / f"{TARGET_NAME}.stg"
    sent_stg = sent_dir / f"{TARGET_NAME}.stg.sent"

    return SyncResult(
        strategy_src=strategy_src,
        sent_src=sent_src,
        strategy_stg_exists=strategy_stg.exists(),
        sent_stg_exists=sent_stg.exists(),
    )


if __name__ == "__main__":
    result = sync_superdom_source()
    print(f"strategy_src={result.strategy_src}")
    print(f"sent_src={result.sent_src}")
    print(f"strategy_stg_exists={result.strategy_stg_exists}")
    print(f"sent_stg_exists={result.sent_stg_exists}")

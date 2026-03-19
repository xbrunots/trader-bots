from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from profit_dll_adapter import inspect_profit_dll
from superdom_runtime import build_sample_runtime
from sync_profit_superdom import ACTIVE_PROFILE, TARGET_NAME, sync_superdom_source


LOCAL_DLL_DIR = Path(r"S:\jocksoft\profit\profitdll")
LOCAL_DLL_PATH = LOCAL_DLL_DIR / "ProfitDLL.dll"


@dataclass(slots=True)
class PreflightStatus:
    strategy_src: str
    sent_src: str
    strategy_stg_exists: bool
    sent_stg_exists: bool
    profit_internal_ready: bool
    dll_path: str | None
    dll_loaded: bool
    dll_missing_exports: list[str]
    dll_signature_spec_loaded: bool
    dll_callbacks_ready: bool
    dll_execution_ready: bool
    runtime_summary: dict
    blocker_external_dom: str | None


def run_preflight() -> PreflightStatus:
    sync_result = sync_superdom_source()
    dll_status = inspect_profit_dll(str(LOCAL_DLL_PATH) if LOCAL_DLL_PATH.exists() else None)
    runtime = build_sample_runtime()
    summary = runtime.summary()

    blocker = None
    if not dll_status.loaded:
        blocker = (
            "ProfitDLL.dll nao encontrada. Sem ela nao e possivel ligar o scalp ao SuperDOM real."
        )
    elif not dll_status.execution_ready:
        blocker = dll_status.blocking_reason or "A DLL foi encontrada, mas ainda nao esta pronta para feed e roteamento oficiais."

    return PreflightStatus(
        strategy_src=str(sync_result.strategy_src),
        sent_src=str(sync_result.sent_src),
        strategy_stg_exists=sync_result.strategy_stg_exists,
        sent_stg_exists=sync_result.sent_stg_exists,
        profit_internal_ready=(sync_result.strategy_stg_exists and sync_result.sent_stg_exists),
        dll_path=str(dll_status.dll_path) if dll_status.dll_path else None,
        dll_loaded=dll_status.loaded,
        dll_missing_exports=dll_status.missing_exports,
        dll_signature_spec_loaded=dll_status.signature_spec_loaded,
        dll_callbacks_ready=dll_status.callbacks_ready,
        dll_execution_ready=dll_status.execution_ready,
        runtime_summary=summary,
        blocker_external_dom=blocker,
    )


if __name__ == "__main__":
    print(json.dumps(asdict(run_preflight()), ensure_ascii=True, indent=2))

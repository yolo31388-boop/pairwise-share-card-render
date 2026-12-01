import pytest
import mobile.sharecard as mod

CASES = [
    ("shr_text_wrap", (1,)),
    ("shr_asset_ready", (1,)),
    ("shr_platform_spec", (1,)),
    ("shr_serial_dedup", (1,)),
    ("shr_callback_owner", (1,)),
    ("shr_report_truth", (1,)),
    ("load_sharecard", (1,)),
    ("build_sharecard", (1,)),
    ("render_sharecard", (1,)),
    ("validate_sharecard", (1,)),
    ("metrics_sharecard", (1,)),
    ("audit_sharecard", (1,)),
    ("fallback_sharecard", (1,)),
    ("determinism_sharecard", (1,)),
    ("replay_sharecard", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

"""
Checks the strategy rules in user_data/strategies/README.md by reading the source, so Freqtrade isn't needed.
Run from the repo root:

    python3 -m pytest freqtrade
"""
import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FOLDER = ROOT / "freqtrade/user_data/strategies"
BASE = "TradelineBase"
# A *Base file holds shared parts and isn't run by a bot.
STRATEGIES = sorted(p.stem for p in FOLDER.glob("*.py") if not p.stem.endswith("Base"))

REQUIRED = {"timeframe", "startup_candle_count", "stoploss", "STOP_ATR"}
BASE_ONLY = {"confirm_trade_entry", "bot_loop_start", "leverage", "protections", "custom_stake_amount"}
CALLS_SUPER = {"custom_exit", "informative_pairs"}


def class_of(name: str) -> ast.ClassDef:
    tree = ast.parse((FOLDER / f"{name}.py").read_text())
    found = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    assert found, f"{name}.py must define class {name}"
    return found[0]


def chain(name: str) -> list[ast.ClassDef]:
    """The strategy's class and the shared classes it extends, up to and without TradelineBase."""
    classes = []
    while name != BASE:
        classes.append(class_of(name))
        bases = [ast.unparse(b) for b in classes[-1].bases]
        assert len(bases) == 1 and bases[0].endswith("Base"), f"{name} must extend {BASE} or one shared *Base class"
        name = bases[0]
    return classes


def settings(cls: ast.ClassDef) -> set[str]:
    """Names the class body gives a value."""
    names = {t.id for n in cls.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    return names | {n.target.id for n in cls.body if isinstance(n, ast.AnnAssign) and n.value}


def methods(cls: ast.ClassDef) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def test_base_has_the_safety_checks():
    assert BASE_ONLY | CALLS_SUPER <= methods(class_of(BASE)).keys()


@pytest.mark.parametrize("name", STRATEGIES)
def test_strategy_follows_the_rules(name):
    classes = chain(name)
    missing = REQUIRED - set().union(*map(settings, classes))
    assert not missing, f"{name} must set {missing}"

    for cls in classes:
        own = methods(cls)
        replaced = BASE_ONLY & (own.keys() | settings(cls))
        assert not replaced, f"{cls.name} must not replace {replaced} from {BASE}"
        for method in CALLS_SUPER & own.keys():
            assert f"super().{method}(" in ast.unparse(own[method]), f"{cls.name}.{method} must call super()"

    indicators = next(m["populate_indicators"] for m in map(methods, classes) if "populate_indicators" in m)
    added = {ast.literal_eval(t.slice) for n in ast.walk(indicators) if isinstance(n, ast.Assign)
             for t in n.targets if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)}
    assert "atr_d" in added, f"{name}.populate_indicators must add the column atr_d"


def test_every_service_runs_an_existing_strategy():
    used = re.findall(r"--strategy (\w+)", (ROOT / "compose.yaml").read_text())
    assert used and set(used) <= set(STRATEGIES)

"""构建费用账本，金额统一使用整数微元（百万分之一元）。"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import Lock


BUILD_COST_LIMIT_MICRO_CNY = 20_000_000  # 同一个项目本轮构建工作的累计费用限额。
_LEDGER_VERSION = 1  # 账本格式版本，未知版本禁止初始化覆盖。

_CREATE_HISTORY = """
CREATE TABLE build_fund_history (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),  -- 账本唯一初始化记录。
    used_micro_cny INTEGER NOT NULL CHECK (used_micro_cny >= 0)  -- 开账前累计费用，微元。
) STRICT
"""

_CREATE_CHARGES = """
CREATE TABLE build_fund_charges (
    charge_id TEXT PRIMARY KEY,  -- 一次可计费发送的本地编号，不含业务数据。
    input_hold INTEGER NOT NULL CHECK (input_hold >= 0),  -- 输入费用预留，微元。
    output_hold INTEGER NOT NULL CHECK (output_hold >= 0),  -- 输出费用预留，微元。
    input_actual INTEGER CHECK (input_actual >= 0),  -- 已回报输入的估计费用，缺报为空。
    output_actual INTEGER CHECK (output_actual >= 0)  -- 已回报输出的估计费用，含推理，缺报为空。
) STRICT
"""


class BuildFundsError(RuntimeError):
    """账本不能安全打开或更新。"""

    def __init__(self) -> None:
        super().__init__("构建费用账本不可用")


@dataclass(frozen=True)
class FundsBalance:
    used_micro_cny: int  # 已结算累计估算，含历史，微元。
    reserved_micro_cny: int  # 在途与缺失回执的保守预留，微元。
    limit_micro_cny: int = BUILD_COST_LIMIT_MICRO_CNY  # 构建工作累计上限，微元。

    def covers(self, amount_micro_cny: int) -> bool:
        return self.used_micro_cny + self.reserved_micro_cny + amount_micro_cny <= self.limit_micro_cny


class BuildFunds:
    """单独持久化，发送入账与余额检查共用同一个写事务。"""

    def __init__(self, path: Path, *, initial_micro_cny: int = 0) -> None:
        if type(initial_micro_cny) is not int or initial_micro_cny < 0:
            raise ValueError("历史构建费用必须为非负整数微元")
        self._uri = path.resolve().as_uri()  # 数据库位置，只初始化时允许创建。
        # 已存在的空文件也可能是被截断的账本，必须拒绝再次开账。
        create = not path.exists()
        with self._write(create=create) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if create and version == 0 and connection.execute("SELECT 1 FROM sqlite_schema").fetchone() is None:
                connection.execute(_CREATE_HISTORY)
                connection.execute(_CREATE_CHARGES)
                connection.execute("INSERT INTO build_fund_history VALUES (1, ?)", (initial_micro_cny,))
                connection.execute(f"PRAGMA user_version = {_LEDGER_VERSION}")
            elif version != _LEDGER_VERSION:
                raise BuildFundsError()
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise BuildFundsError()
            self._read_balance(connection)

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        mode = "rwc" if create else "rw"
        try:
            with closing(sqlite3.connect(f"{self._uri}?mode={mode}", uri=True)) as connection:
                yield connection
        except (OverflowError, sqlite3.Error) as error:
            raise BuildFundsError() from error

    @contextmanager
    def _write(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connection(create=create) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _read_balance(connection: sqlite3.Connection) -> FundsBalance:
        history = connection.execute("SELECT used_micro_cny FROM build_fund_history WHERE singleton = 1").fetchone()
        if history is None:
            raise BuildFundsError()
        actual_input, actual_output, held_input, held_output = connection.execute("""
            SELECT COALESCE(SUM(input_actual), 0), COALESCE(SUM(output_actual), 0),
                COALESCE(SUM(input_hold) FILTER (WHERE input_actual IS NULL), 0),
                COALESCE(SUM(output_hold) FILTER (WHERE output_actual IS NULL), 0)
            FROM build_fund_charges
        """).fetchone()
        return FundsBalance(history[0] + actual_input + actual_output, held_input + held_output)

    def balance(self) -> FundsBalance:
        with self._connection() as connection, connection:
            connection.execute("BEGIN")
            return self._read_balance(connection)

    def reserve(self, charge_id: str, input_micro_cny: int, output_micro_cny: int) -> bool:
        with self._write() as connection:
            if not self._read_balance(connection).covers(input_micro_cny + output_micro_cny):
                return False
            connection.execute(
                "INSERT INTO build_fund_charges (charge_id, input_hold, output_hold) VALUES (?, ?, ?)",
                (charge_id, input_micro_cny, output_micro_cny),
            )
            return True

    def settle(self, charge_id: str, input_micro_cny: int | None, output_micro_cny: int | None) -> FundsBalance:
        with self._write() as connection:
            updated = connection.execute("""
                UPDATE build_fund_charges
                SET input_actual = COALESCE(input_actual, ?), output_actual = COALESCE(output_actual, ?)
                WHERE charge_id = ?
            """, (input_micro_cny, output_micro_cny, charge_id))
            if updated.rowcount != 1:
                raise BuildFundsError()
            return self._read_balance(connection)


@dataclass
class _MemoryCharge:
    input_hold: int  # 输入费用预留，单位微元。
    output_hold: int  # 输出费用预留，单位微元。
    input_actual: int | None = None  # 已回报输入的估计费用，缺报为空。
    output_actual: int | None = None  # 已回报输出的估计费用，缺报为空。


class MemoryBuildFunds:
    """未注入正式账本的隔离执行使用内存，不在真实目录落库。"""

    def __init__(self) -> None:
        self._charges: dict[str, _MemoryCharge] = {}  # 按发送编号保存每项预留和已回报估算。
        self._lock = Lock()  # 余额检查与扣款互斥，语义与持久账本一致。

    def _read_balance(self) -> FundsBalance:
        used = reserved = 0
        for charge in self._charges.values():
            used += (charge.input_actual or 0) + (charge.output_actual or 0)
            if charge.input_actual is None:
                reserved += charge.input_hold
            if charge.output_actual is None:
                reserved += charge.output_hold
        return FundsBalance(used, reserved)

    def balance(self) -> FundsBalance:
        with self._lock:
            return self._read_balance()

    def reserve(self, charge_id: str, input_micro_cny: int, output_micro_cny: int) -> bool:
        with self._lock:
            if not self._read_balance().covers(input_micro_cny + output_micro_cny):
                return False
            if charge_id in self._charges:
                raise BuildFundsError()
            self._charges[charge_id] = _MemoryCharge(input_micro_cny, output_micro_cny)
            return True

    def settle(self, charge_id: str, input_micro_cny: int | None, output_micro_cny: int | None) -> FundsBalance:
        with self._lock:
            charge = self._charges.get(charge_id)
            if charge is None:
                raise BuildFundsError()
            if charge.input_actual is None:
                charge.input_actual = input_micro_cny
            if charge.output_actual is None:
                charge.output_actual = output_micro_cny
            return self._read_balance()

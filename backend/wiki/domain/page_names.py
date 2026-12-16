"""候选编辑与交付共用的待补链接名称范围，禁止路径和系统设备名。"""

import re

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_RESERVED = {"escalations", "skill", "schema", "index", "con", "prn", "aux", "nul", "clock"}


def is_deferred_link_name(key: str) -> bool:
    """待补链接只接受裸名，例如待导入合同的页面名。"""
    return (len(key) <= 128 and _NAME.fullmatch(key) is not None and key not in _RESERVED
            and re.fullmatch(r"(com|lpt)[0-9]", key) is None)

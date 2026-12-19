from __future__ import annotations

import py_compile


def verify_python_syntax(file_path: str) -> tuple[bool, str]:
    try:
        py_compile.compile(str(file_path), doraise=True)
        return True, "OK"
    except py_compile.PyCompileError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)

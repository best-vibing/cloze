"""모델 모듈 하나만 import해도 외래 키가 풀리는지. 워커는 users 모델을 import하지 않아
세트를 처리할 때마다 flush가 실패했다(시연 기기 통합 실측에서 발견). 테스트 프로세스는 다른
테스트가 모든 모델을 import해 가려지므로, 새 인터프리터에서 확인한다."""

import subprocess
import sys

import pytest

MODULES = ["users", "documents", "blank_sets", "blanks", "llm_calls", "pages"]


@pytest.mark.parametrize("module", [*MODULES, "../../worker/run"])
def test_each_model_module_resolves_its_foreign_keys(module: str) -> None:
    name = "cloze.worker.run" if module.endswith("run") else f"cloze.infra.db.{module}"
    code = f"import {name}\nfrom cloze.infra.db import Base\nBase.metadata.sorted_tables\n"
    result = subprocess.run(  # noqa: S603  # 고정된 인자로 이 저장소의 모듈만 import한다
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr[-500:]

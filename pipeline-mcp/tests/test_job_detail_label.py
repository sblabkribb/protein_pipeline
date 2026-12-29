"""상태 문구의 작업 식별자는 백엔드 이름을 지어내지 않는다.

예전에는 어디서 돌든 `detail="runpod_job_id=..."` 라고 적었다. RunPod 이
아니라 우리 GPU 워커(가비아)에서 도는 작업까지 그렇게 보여서, 화면만 보고는
어디서 돌았는지 알 수 없었고 실제로 오해를 샀다. 라벨은 중립적인 `job_id=`
하나뿐이어야 한다 - 어느 백엔드를 탔는지는 옆에 쓰는 job payload 가 적는다.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "pipeline_mcp"
FILES = ("pipeline.py", "tools.py")
# detail= 로 넘기는 문자열 안에 백엔드 이름이 박혀 있으면 안 된다.
BACKEND_NAMED = re.compile(r"detail=f?\"[^\"]*(runpod|gabia|bop|local_http)[^\"]*job_id", re.I)


def test_no_backend_name_in_job_detail() -> None:
    offenders = []
    for name in FILES:
        text = (SRC / name).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if BACKEND_NAMED.search(line):
                offenders.append(f"{name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "상태 문구가 백엔드 이름을 지어내고 있다. `job_id=` 를 쓸 것:\n"
        + "\n".join(offenders)
    )


def test_the_neutral_label_is_actually_used() -> None:
    """위 검사가 아무 데서도 안 쓴다 로 통과하는 것을 막는다."""
    found = sum(
        (SRC / name).read_text(encoding="utf-8").count("job_id={job_id}")
        for name in FILES
    )
    assert found >= 10, f"job_id= 를 쓰는 자리가 {found} 곳뿐이다"

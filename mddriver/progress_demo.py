"""Read-only simulation of the same register groups and E350 edges used by the workbench."""

from .job_progress import PROGRAMS, JobProgress


def demo_frames(program: int) -> list[dict]:
    spec = PROGRAMS[program]
    driver = {
        "enabled": True,
        "status": "就绪",
        "phase": "ready",
        "busy": False,
        "action": None,
        "uncertain": False,
        "note": "模拟电批",
    }
    job = JobProgress(program, None, None, lambda: None, calibration_required=True, driver_state=driver.copy)
    target = job.view["target_torque"]
    frames = []
    elapsed = 0

    def emit(raw: tuple[int, ...], seconds: int, *, stopped: bool = False) -> None:
        nonlocal elapsed
        elapsed += seconds
        reading = spec.decode(raw)
        assert reading is not None
        job.observe(reading, stopped=stopped)
        frames.append({**job.view, "elapsed": elapsed})

    for code in (10, 100, 102):
        emit((code,) + (10,) * (spec.words // 2 - 1), 0 if code == 10 else 2)
    if spec.assembly:
        emit((0, 10, 10), 0)
        emit((1, 10, 10), 5)
        emit((2, 10, 10), 1)

    def signal(screw: int, action: int) -> tuple[int, ...]:
        return (3, screw, action) if spec.assembly else (screw, action + 1)

    for screw in range(spec.count):
        emit(signal(screw, 0), 4 if spec.assembly and not screw else 1 if elapsed else 0)
        emit(signal(screw, 1), 3)
        for passed in (False, True) if screw == spec.count - 2 else (True,):
            driver.update(status="拧紧中", phase="running", busy=True, action="tighten")
            emit(signal(screw, 2), 4)
            result = {
                "torque": round(target + (5, 12, 8, 18, 4, 11)[screw] / 1000, 3) if passed else 0.980,
                "angle": 167 + screw * 3 if passed else 132,
                "target_torque": target,
                "result": "正常" if passed else "扭矩不足",
                "ok": passed,
            }
            driver.update(status=result["result"], phase="done", busy=False)
            job.record(job.current, result, passed)
            emit(signal(screw, 3), 3)
            driver.update(status="就绪", phase="ready", action=None)
    emit(signal(spec.count - 1, 3), 2, stopped=True)
    return frames

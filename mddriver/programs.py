"""Program IDs and test plate capabilities exposed by the workflow API."""

from dataclasses import dataclass

HOME_STATION = "LM6"
STATION_TASKS = {"go_lm1": "LM1", "go_lm2": "LM2"}


@dataclass(frozen=True)
class Program:
    name: str
    station: str | None = None
    requires_plate: bool = False
    capability: str | None = None
    int2_options: tuple[tuple[int, str], ...] = ()
    int2_default: int | None = None
    int3_options: tuple[tuple[int, str], ...] = ()
    int3_default: int | None = None


PROGRAMS = {
    1: Program("IDLE"),
    2: Program("酶标仪电源", "LM1", int2_options=((0, "关机"), (1, "开机")), int2_default=1),
    3: Program("从标准盘架取盘", "LM4", True),
    4: Program("将盘放入中转位", "LM1", True, "standard"),
    5: Program("将盘从中转位放入酶标仪 stage", "LM1", True, "standard"),
    6: Program("将盘从 stage 取出，翻转 180° 至 bottom 后放回 stage", "LM1", True, "long_edge_flip"),
    7: Program("将盘从 stage 取出，绕 Rz 旋转 180° 后放回 stage", "LM1", True, "rz_rotation"),
    8: Program("将标准盘从 stage 取出放入中转位", "LM1", True, "standard"),
    9: Program("从中转位取盘", "LM1", True, "standard"),
    10: Program("将盘放回标准盘架", "LM4", True),
    11: Program("将盘从 stage 取出，按下盘上按钮后放回 stage", "LM1", True, "button"),
    12: Program("视觉拍照检测", "LM1", int3_options=((1, "开关机拍照"), (2, "stage 放入检测拍照")), int3_default=1),
    13: Program("放置水盘到 stage", "LM1", True, "water"),
    14: Program("从 stage 取水盘", "LM1", True, "water"),
    15: Program("电机装配", "LM1"),
    16: Program("导轨装配", "LM1"),
    17: Program("背板锁付", "LM1"),
}

# E350 torque registers and result comparisons use integer millinewton-metres.
ASSEMBLY_TORQUE_MNM = {15: 1400, 16: 1600, 17: 1600}
ASSEMBLY_PROGRAMS = tuple(ASSEMBLY_TORQUE_MNM)
PROGRAM_SHORTCUTS = {f"/api/tasks/program-{pid}": pid for pid in ASSEMBLY_PROGRAMS}

# Programs whose robot plan waits for a camera handshake; they run as `vision` tasks.
VISION_PROGRAMS = frozenset({11, 12})


@dataclass(frozen=True)
class Plate:
    name: str | None
    long_edge_flip: bool = False
    short_edge_flip: bool = False
    rz_rotation: bool = True
    button: bool | None = False
    note: str | None = None
    water: bool = False

    @property
    def standard(self) -> bool:
        return not self.water


# Source: 测试盘统计-PDF.pdf, pp. 1–3. An empty source cell is represented by None.
PLATES = {
    1: Plate("Luminescence Verification plate", long_edge_flip=True, button=True),
    2: Plate("SpectraTest LM1 Validation plate", long_edge_flip=True, button=True),
    3: Plate("SpectraTest FL1 Validation plate", long_edge_flip=True),
    4: Plate("Absorbance Verification plate"),
    5: Plate("Transport Alignment plate"),
    6: Plate("Muti-Mode Linearity Verification V3 plate"),
    7: Plate("SpectraTest ABS1 Validation plate"),
    8: Plate("Muti-Mode Linearity Verification V2 plate"),
    9: Plate("FP plate"),
    10: Plate("UV plate"),
    11: Plate("SpectraTest ABS2 Validation plate"),
    12: Plate("水盘", water=True, button=None, note="冷冻放置"),
    13: Plate("水盘", water=True, button=None),
    14: Plate("水盘", water=True, button=None),
    15: Plate("水盘", water=True, button=None),
    16: Plate("水盘", water=True, button=None),
    17: Plate("水盘", water=True, button=None),
    18: Plate("水盘", water=True, button=None),
}


def validate_int3(program: Program, int3: object) -> int | None:
    if not program.int3_options:
        if int3 is not None:
            raise ValueError("此程序不接受 int3")
        return None
    if int3 is None:
        int3 = program.int3_default
    if type(int3) is not int or int3 not in dict(program.int3_options):
        labels = "、".join(f"{value}({name})" for value, name in program.int3_options)
        raise ValueError(f"int3 必须是 {labels}")
    return int3


def validate_program(program_id: object, int2: object) -> tuple[Program, int | None]:
    if type(program_id) is not int or program_id not in PROGRAMS:
        raise ValueError(f"program_id 必须是 1–{max(PROGRAMS)} 的整数")
    if program_id in ASSEMBLY_PROGRAMS and int2 is not None:
        raise ValueError(f"程序 {program_id} 不接受 int2")
    program = PROGRAMS[program_id]
    if int2 is None:
        int2 = program.int2_default
    if program.int2_options:
        if type(int2) is not int or int2 not in dict(program.int2_options):
            raise ValueError("酶标仪电源 int2 必须是 0（关机）或 1（开机）")
        return program, int2
    if int2 is None and not program.requires_plate:
        return program, None
    if type(int2) is not int or int2 not in PLATES:
        raise ValueError("int2 必须是测试盘序号 1–18")
    if program.capability == "standard" and not PLATES[int2].standard:
        raise ValueError(f"程序 {program_id} 仅支持 1–11 号标准盘，不支持水盘")
    if program.capability == "water" and not PLATES[int2].water:
        raise ValueError("请指定水盘序号 12–18")
    if program.capability and getattr(PLATES[int2], program.capability) is not True:
        raise ValueError(f"测试盘 {int2} 在 PDF 中未标注支持程序 {program_id}")
    return program, int2

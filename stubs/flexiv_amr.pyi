from typing import Any

class AmrException(Exception): ...
class AmrConnectionError(Exception): ...
class AmrIOError(Exception): ...
class AmrRobotError(Exception): ...
class AmrTimeoutError(Exception): ...

class SeerPortOptions:
    config_port: int
    control_port: int
    navigation_port: int
    operation_port: int
    push_port: int
    status_port: int
    def __init__(self) -> None: ...

class SeerTimeoutOptions:
    connect_timeout_ms: int
    recv_timeout_ms: int
    send_timeout_ms: int
    def __init__(self) -> None: ...

class SeerAmrOptions:
    auto_connect: bool
    auto_reconnect: bool
    host: str
    ports: SeerPortOptions
    time_out: SeerTimeoutOptions
    def __init__(self) -> None: ...

class SeerAmrInfo:
    amr_id: str
    amr_model_name: str
    amr_name: str
    amr_note: str
    current_map: str
    dsp_version: str
    gyro_version: str
    map_version: str
    modbus_version: str
    model_version: str
    netprotocol_version: str
    robokit_version: str
    def __init__(self) -> None: ...

class SeerAmrPose:
    angle: float
    confidence: float
    current_station: str
    last_station: str
    localization_method: int
    x: float
    y: float
    def __init__(self) -> None: ...

class SeerAmrRunInfo:
    controller_humi: float
    controller_temp: float
    controller_voltage: float
    mileage: float
    time: float
    today_mileage: float
    total_time: float
    def __init__(self) -> None: ...

class SeerAmrSpeed:
    is_stop: bool
    r_spin: float
    r_steer: float
    r_steer_angles: list[float]
    r_vx: float
    r_vy: float
    r_w: float
    spin: float
    steer: float
    steer_angles: list[float]
    vx: float
    vy: float
    w: float
    def __init__(self) -> None: ...

class SeerAudioStatus:
    count: int
    loop: bool
    sound_name: str
    status: int
    def __init__(self) -> None: ...

class SeerBatteryStatus:
    auto_charge: bool
    battery_cycle: int
    battery_level: float
    battery_temp: float
    battery_user_data: str
    charging: bool
    current: float
    extra: str
    manual_charge: bool
    max_charge_current: float
    max_charge_voltage: float
    voltage: float
    def __init__(self) -> None: ...

class SeerBlockStatus:
    block_id: int
    block_reason: int
    block_x: float
    block_y: float
    blocked: bool
    slow_id: int
    slow_reason: int
    slow_x: float
    slow_y: float
    slowed: bool
    def __init__(self) -> None: ...

class SeerDigitalInput:
    id: int
    source: str
    status: bool
    valid: bool
    def __init__(self) -> None: ...

class SeerDigitalOutput:
    id: int
    source: str
    status: bool
    def __init__(self) -> None: ...

class SeerEmergencyStatus:
    driver_emc: bool
    electric: bool
    emergency: bool
    soft_emc: bool
    def __init__(self) -> None: ...

class SeerEncoderData:
    legacy_encoder_pulses: list[int]
    @property
    def motor_encoders(self) -> list[Any]: ...
    def __init__(self) -> None: ...

class SeerImuHeader:
    data_nsec: str
    frame_id: str
    pub_nsec: str
    seq: str
    def __init__(self) -> None: ...

class SeerImuData:
    acc_x: float
    acc_y: float
    acc_z: float
    header: SeerImuHeader
    pitch: float
    qw: float
    qx: float
    qy: float
    qz: float
    roll: float
    rot_off_x: int
    rot_off_y: int
    rot_off_z: int
    rot_x: float
    rot_y: float
    rot_z: float
    yaw: float
    def __init__(self) -> None: ...

class SeerIoData:
    digital_inputs: list[SeerDigitalInput]
    digital_outputs: list[SeerDigitalOutput]
    def __init__(self) -> None: ...

class SeerLaserBeam:
    angle: float
    dist: float
    is_obstacle: bool
    is_virtual: bool
    rssi: float
    valid: bool
    def __init__(self) -> None: ...

class SeerLaserDeviceInfo:
    device_name: str
    max_angle: float
    max_range: float
    min_angle: float
    min_range: float
    pub_step: float
    real_step: float
    scan_freq: float
    time_increment: float
    def __init__(self) -> None: ...

class SeerLaserHeader:
    data_nsec: str
    frame_id: str
    pub_nsec: str
    seq: str
    def __init__(self) -> None: ...

class SeerLaserInstallInfo:
    upside: bool
    x: float
    y: float
    yaw: float
    z: float
    def __init__(self) -> None: ...

class SeerLaser:
    beams: list[SeerLaserBeam]
    device_info: SeerLaserDeviceInfo
    header: SeerLaserHeader
    install_info: SeerLaserInstallInfo
    use_for_loc: bool
    def __init__(self) -> None: ...

class SeerLaserData:
    lasers: list[SeerLaser]
    def __init__(self) -> None: ...

class SeerMotorStatus:
    calib: bool
    can_id: int
    can_router: int
    current: float
    emc: bool
    encoder: float
    err: bool
    error_code: int
    motor_name: str
    passive: bool
    position: float
    speed: float
    stop: bool
    temperature: float
    type: int
    voltage: float
    def __init__(self) -> None: ...

class SeerNavigationStatus:
    finished_path: list[str]
    target_id: str
    task_status: int
    task_type: int
    unfinished_path: list[str]
    def __init__(self) -> None: ...

class SeerOpenLoopMotionCommand:
    duration: int | None
    real_steer: float | None
    steer: int | None
    vx: float | None
    vy: float | None
    w: float | None
    def __init__(self) -> None: ...

class SeerPathNaviCommand:
    angle: float | None
    duration: float | None
    id: str | None
    max_acc: float | None
    max_speed: float | None
    max_wacc: float | None
    max_wspeed: float | None
    method: str | None
    orientation: float | None
    source_id: str | None
    spin: bool | None
    task_id: str | None
    def __init__(self) -> None: ...

class SeerRelocationRequest:
    angle: float | None
    home: bool | None
    is_auto: bool | None
    length: float | None
    x: float | None
    y: float | None
    def __init__(self) -> None: ...

class SeerRotationCommand:
    angle: float | None
    mode: int | None
    vw: float | None
    def __init__(self) -> None: ...

class SeerSensorInfoData:
    @property
    def data(self) -> Any: ...
    def __init__(self) -> None: ...

class SeerTaskState:
    status: int
    task_id: str
    type: int
    def __init__(self) -> None: ...

class SeerTaskStatus:
    closest_target: str
    distance: float
    info: str
    percentage: float
    source_name: str
    target_name: str
    task_states: list[SeerTaskState]
    def __init__(self) -> None: ...

class SeerTaskListStatus:
    action_group_id: int
    action_ids: list[int]
    @property
    def data(self) -> Any: ...
    loop: bool
    task_id: int
    task_list_name: str
    task_list_status: int
    def __init__(self) -> None: ...

class SeerTranslationCommand:
    dist: float | None
    mode: int | None
    vx: float | None
    vy: float | None
    def __init__(self) -> None: ...

class SeerUltrasonicNode:
    dist: float
    id: int
    valid: bool
    def __init__(self) -> None: ...

class SeerUltrasonicData:
    ultrasonic_nodes: list[SeerUltrasonicNode]
    def __init__(self) -> None: ...

class SeerAmrClient:
    def __init__(self, options: SeerAmrOptions) -> None: ...
    def cancel_navigation(self) -> bool: ...
    def cancel_relocation(self) -> bool: ...
    def clear_errors(self) -> bool: ...
    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def download_audio(self, name: str) -> bytes: ...
    def execute_fixed_path_navigation(self, command: SeerPathNaviCommand) -> bool: ...
    def execute_open_loop_motion(self, command: SeerOpenLoopMotionCommand) -> bool: ...
    def execute_rotation(self, command: SeerRotationCommand) -> bool: ...
    def execute_specified_path_navigation(self, commands: list[SeerPathNaviCommand]) -> bool: ...
    def execute_translation(self, command: SeerTranslationCommand) -> bool: ...
    def get_amr_info(self) -> SeerAmrInfo: ...
    def get_amr_pose(self) -> SeerAmrPose: ...
    def get_amr_run_info(self) -> SeerAmrRunInfo: ...
    def get_amr_speed(self) -> SeerAmrSpeed: ...
    def get_audio_status(self) -> SeerAudioStatus: ...
    def get_battery_status(self) -> SeerBatteryStatus: ...
    def get_block_status(self) -> SeerBlockStatus: ...
    def get_emergency_status(self) -> SeerEmergencyStatus: ...
    def get_encoder_data(self) -> SeerEncoderData: ...
    def get_imu_data(self) -> SeerImuData: ...
    def get_io_data(self) -> SeerIoData: ...
    def get_laser_data(self, return_beams3d: bool = False) -> SeerLaserData: ...
    def get_location_status(self) -> int: ...
    def get_motor_status(self, motor_names: list[str] = ...) -> list[SeerMotorStatus]: ...
    def get_navigation_status(self) -> SeerNavigationStatus: ...
    def get_sensor_info(self, depth_cameras: list[str]) -> SeerSensorInfoData: ...
    def get_task_list_status(self) -> SeerTaskListStatus: ...
    def get_task_status(self) -> SeerTaskStatus: ...
    def get_ultrasonic_data(self) -> SeerUltrasonicData: ...
    def is_connected(self) -> bool: ...
    def is_control_seized(self) -> bool: ...
    def pause_audio(self) -> bool: ...
    def pause_navigation(self) -> bool: ...
    def perform_relocation(self, relocation: SeerRelocationRequest) -> bool: ...
    def play_audio(self, name: str, loop: bool = False) -> bool: ...
    def release_control(self) -> bool: ...
    def resume_navigation(self) -> bool: ...
    def seize_control(self, name: str) -> bool: ...
    def set_digital_output(self, id: int, status: bool) -> bool: ...
    def set_digital_outputs(self, outputs: list[tuple[int, bool]]) -> bool: ...
    def set_soft_emergency_stop(self, active: bool) -> bool: ...
    def stop_open_loop_motion(self) -> bool: ...
    def upload_audio(self, audio_file: str) -> bool: ...

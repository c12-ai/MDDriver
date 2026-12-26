// Fields used by the task page. Capabilities absent on older peers stay optional.
export interface Program {
  program_id: number
  name: string
  station?: string | null
  requires_plate?: boolean
  capability?: string | null
  int2_options?: [number, string][]
  int3_options?: [number, string][]
  int2_default?: number | null
  int3_default?: number | null
}
export type Plate = { int2:number, name?:string|null } & Record<string, unknown>
export type Home = { kind:'home', name:string, station:string }
export interface ArmStatus {
  remote:boolean
  safety_ok:boolean
  motor:boolean
  request:boolean
  running:boolean
  paused:boolean
  fault:boolean
  plan_id:number | null
}
export interface VehicleStatus {
  pose:{current_station?:string}
  emergency:{active:boolean}
  navigation:{task_status:number, task_status_text:string}
  speed:{is_stop:boolean}
  location_status:number
}
export type Failure = {
  program_id:number, stage:string, trace:string, start_acknowledged:boolean|null,
  before_id:number|null, elapsed_ms:number, last?:ArmStatus|null
}
export interface Connection {
  [field:string]:unknown
  session_connected:boolean
  connection_id:number
  can_configure:boolean
  can_reconfigure?:boolean
  can_save_endpoint?:boolean
  sdk_available?:boolean
  host:string
  endpoint:string
  start_allowed?:boolean
  blocked_reason?:string|null
  control_locked?:boolean
  startup_failure?:Failure|null
  inputs:Record<string,number|null>
  outputs:Record<string,number|null>
}
export interface Device<S = ArmStatus | VehicleStatus> {
  path:string
  config:Connection|null
  sample:{status:S,sampled_at:number}|null
  fresh:boolean
  error:string
}
export interface Devices {
  robot:Device<ArmStatus>
  agv:Device<VehicleStatus>
}
export type Push<S> = {config:Connection, sample:Device<S>['sample'], error?:string}
interface TaskParameters {
  home:{target_ids:string[]}
  navigate:{target_ids:string[]}
  vision:{program_id:number,int2:number|null,int3?:number|null}
  program:{program_id:number,int2:number|null}
}
export type QueueTask = {
  [K in keyof TaskParameters]: {
    id:string, message:string, kind:K, parameters:TaskParameters[K] & {force_calibration?:boolean}
  }
}[keyof TaskParameters]
export interface Queue {
  active:QueueTask|null
  pending:QueueTask[]
  history:(QueueTask & {state:'completed'|'failed'|'cancelled'|'unknown'})[]
  paused:boolean
  pause_reason?:string
}
export type ServerTask = {http_status:number|null, message:string, path:string}
export type Preview = {enabled:boolean, viewers:number, cameras_available:boolean, cameras_online:number}
type Frame = {
  robot:Push<ArmStatus>
  agv:Push<VehicleStatus>
  task_report:{task:ServerTask|null}
  queue:Queue
  preview:Preview
}
export type Snapshot = Omit<Frame, 'task_report'|'queue'> & {
  task_report:Frame['task_report'] | null
  queue:Queue|null
}
export type Events = Frame & {snapshot:Snapshot}
export type EndpointAction = 'connect'|'disconnect'|'reconnect'|'save'
export type ControlAction = 'pause'|'resume'|'stop'|'clear_errors'|'set_speed'
export type ProgramBody = {
  program_id:number, confirmed:boolean, int2?:number, int3?:number,
  force_calibration?:boolean, connection_id?:number
}
export type DeviceName = keyof Devices

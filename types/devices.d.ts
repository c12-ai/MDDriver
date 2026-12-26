import type { ArmStatus, Connection } from './tasks'

export interface RobotConfig extends Connection {
  mode:'robot'|'disconnected'
  supports_register_io?:boolean
  supports_status_poll?:boolean
  exclusive_control_word:boolean
  manual_write_allowed?:boolean
  port:number
  unit_id:number
  plan_id:number
  route_address:number
  route_index:number
  control_addresses?:number[]
}
export type AgvConfig = Pick<Connection, 'connection_id'|'session_connected'|'can_configure'
  |'sdk_available'|'endpoint'|'host'|'blocked_reason'> & {
  mode:'agv'|'disconnected'
  supports_status_poll?:boolean
  stations?:string[]
  status_port:number
  control_port:number
  navigation_port:number
  config_port:number
  operation_port:number
  connect_timeout_ms:number
  send_timeout_ms:number
  recv_timeout_ms:number
}
export type ArmFeedback = Partial<ArmStatus> & {registers?:Record<number,number>}
export interface AgvFeedback {
  battery?:{battery_percent?:number, charging?:boolean, auto_charge?:boolean, manual_charge?:boolean,
    voltage?:number, current?:number, battery_temp?:number}
  pose?:{confidence?:number, x?:number, y?:number, angle_deg?:number, angle?:number, current_station?:string,
    last_station?:string, localization_method?:number}
  navigation?:{task_status?:number, task_status_text?:string, target_id?:string, unfinished_path?:string[], finished_path?:string[]}
  task?:{percentage?:number, distance?:number, closest_target?:string}
  emergency?:{active?:boolean, emergency?:boolean, driver_emc?:boolean, soft_emc?:boolean, electric?:boolean}
  block?:{blocked?:boolean, slowed?:boolean, block_reason_text?:string, block_id?:number}
  speed?:{is_stop?:boolean, vx?:number, vy?:number, w?:number}
  location_status?:number
  location_status_text?:string
  info?:{amr_name?:string, amr_id?:string, amr_model_name?:string, current_map?:string, robokit_version?:string}
}
export type ManualEntry = {
  time:string, function:string, addrText:string, valueText:string, wordsText:string, ok:boolean, error:string
}
export type RegisterWrite = {address:number, elapsed_ms:number, acknowledged:boolean, io_name?:string} & (
  {function:'FC05', value:boolean} | {function:'FC10', words:number[]}
)
export type Step = {state:string, label:string}
export type Navigation = {
  api_label?:string, source_id?:string, target_ids?:string[], task_ids?:string[], warnings?:string[]
}
export type Reply = {connection_id?:number, session_connected?:boolean, message?:string}
type Readout<S> = Reply & {ok:boolean, skipped?:boolean, status?:S|null, sampled_at?:number|null}
type WithConfig<C> = {ok:true, config:C} | {ok:false}
type RobotReply = Readout<ArmFeedback> & {
  outcome?:string, steps?:Step[], register_writes?:RegisterWrite[], write?:RegisterWrite
}
export type DeviceResponse<Path extends string> =
  Path extends '/api/config' ? RobotConfig :
  Path extends '/api/agv/config' ? AgvConfig :
  Path extends `/api/agv/${'connection'|'settings'|'disconnect'}` ? Readout<AgvFeedback> & WithConfig<AgvConfig> :
  Path extends `/api/agv/${string}` ? Readout<AgvFeedback> & Navigation :
  Path extends `/api/${'connection'|'settings'|'disconnect'}` ? RobotReply & WithConfig<RobotConfig> :
  RobotReply

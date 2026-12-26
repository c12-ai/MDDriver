export type Targets = {torque:number, speed:number, angle:number}
export type Entry = {speed:number, limit:number, angle:number}
export type Pickup = {speed:number, limit:number, duration_ms:number}
type Limits = {minimum:number, maximum:number, rpm:number, device:string, unit:number}
type Profile = Targets & {
  first_speed:number, third_speed:number, free_speed:number, free_limit:number, duration:number,
  reverse_steps:[number,number,number,number][]
}
type Process = {
  tightening_type:number, first_angle:number, seat:number, finish:number,
  hold:number, float_angle:number, slip_angle:number
}
type Inspected = Profile & ({mode:0} | ({mode:1} & Process))
export type Control = {
  revision:number, busy:boolean, uncertain:boolean, status:string, note:string, limits:Limits,
  task:number, current?:boolean, op?:string, trace?:string|null, aux?:number, rpm?:number, start_ack_ms?:number
} & (({ready:true} & Inspected) | ({ready:false, mode?:number} & Partial<Profile>))
export type Sample = {
  revision:number, sampled:number, inputs?:number, outputs?:number, count?:number, aux?:number,
  mode?:number, rpm?:number, fault?:number, errors:string[],
  task?:{number:number, torque:number, angle:number, elapsed:number, code:number, result:string}
}
type Handshake = {
  phase:'off'|'waiting'|'sync'|'ready'|'running'|'done'|'ack_timeout'|'fault'
  note:string, enabled:boolean, manual_debug:boolean, stopped:boolean, timeout_ms:number,
  torque?:number, pickup?:Pickup|null,
  req:boolean|null, busy:boolean|null, done:boolean|null, ok:boolean|null,
  pickup_req:boolean|null, pickup_busy:boolean|null, pickup_done:boolean|null, pickup_ok:boolean|null
}
type Timing = 'connect_ms'|'response_ms'|'idle_ms'|'poll_ms'
type Endpoint = {host:string, port:number, unit:number}
type Bounds = {torque_min_nm:string, torque_max_nm:string, max_rpm:number}
export type Settings = {
  configured:boolean, enabled:boolean, can_authorize:boolean, can_configure:boolean, revision:number,
  robot_revision:number, robot_connected:boolean, idle:boolean, recording?:string|null,
  config:Endpoint & Record<Timing,number>, handshake:Handshake,
  defaults:Targets & {pickup:Pickup, entry:Entry, entry_enabled:boolean, free_duration_ms:number, bounds:Bounds}
} & ({live:true, control:Control, limits:Limits} | {live:false, control:null, limits:Limits|null})
export type ConnectionBody = Endpoint & Partial<Record<Timing,number>> & {
  revision:number, control?:({manual:true, confirmed:true} & Bounds) | {manual:false}
}
export type Field = {
  key:string, unit:string, label:string, digits:number, low:number, high:number,
  register:number, words:number, readonly:boolean
}
export type Group = {
  id:'basic'|'steps'|'reverse'|'free'|'calibration'|'home'|'system'
  title:string, global:boolean, fields:Field[]
}
export type Catalog = {groups:Group[], baud:number[]}
export type Snapshot = {revision:number, values:Record<string,number>, errors:Record<string,string>}
export type ToolPath = 'manual'|'connection'|'handshake'|'disconnect'
export type ToolApi = ToolPath|'manual/state'|'status'|'metrics'|'parameters'|`parameters?${string}`|'diagnostic'
export type ToolResponse<P extends ToolApi> =
  P extends 'manual'|'manual/state' ? Control :
  P extends 'metrics' ? Sample :
  P extends 'parameters' ? Catalog :
  P extends `parameters?${string}` ? Snapshot :
  P extends 'diagnostic' ? unknown : Settings
export type Command = {
  action?:string, revision?:number, robot_revision?:number, confirmed?:boolean, [key:string]:unknown
}
export type Confirmation = {path:ToolPath, body:Command, trace?:string}
export type MotionBody = {
  action:string, revision:number, task?:number, confirm?:string, duration_ms?:number, entry?:Entry
}

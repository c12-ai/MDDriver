// Named controls in the bundled HTML. Unclassified IDs expose only HTMLElement.
export type RobotControl<Id extends string> =
  Id extends 'manual-write-rows' | 'register-write-rows' ? HTMLTableSectionElement :
  Id extends 'tab-robot' | 'tab-agv' | 'connect-button' | 'save-settings-button'
    | 'add-route-button' | 'start-button' | 'manual-write-button' | 'refresh-button'
    | 'disconnect-button' | 'agv-connect-button' | 'agv-save-stations-button'
    | 'agv-nav-button' | 'agv-pause-button' | 'agv-resume-button' | 'agv-cancel-button'
    | 'agv-clear-error-button' | 'agv-refresh-button' | 'agv-disconnect-button' ? HTMLButtonElement :
  Id extends 'io-options' | 'register-details' | 'register-map' | 'agv-connection-options'
    | 'agv-stations-panel' | 'agv-nav-options' | 'agv-raw-details' ? HTMLDetailsElement :
  Id extends 'connection-form' | 'settings-form' | 'start-form' | 'manual-write-form'
    | 'agv-connection-form' | 'agv-settings-form' | 'agv-nav-form' ? HTMLFormElement :
  Id extends 'robot-ip' | 'robot-port' | 'robot-plan' | 'robot-route-index' | 'robot-unit'
    | 'io-clear-error' | 'io-start' | 'io-allow-move' | 'io-validate' | 'io-motor-on'
    | 'io-safety-ok' | 'io-remote' | 'io-request' | 'io-running' | 'io-paused' | 'io-fault'
    | 'io-motor' | 'exclusive-control-word' | 'confirmed' | 'manual-write-address'
    | 'manual-write-value' | 'auto-refresh' | 'agv-ip' | 'agv-status-port'
    | 'agv-control-port' | 'agv-navigation-port' | 'agv-config-port' | 'agv-operation-port'
    | 'agv-connect-timeout' | 'agv-send-timeout' | 'agv-recv-timeout' | 'agv-stations'
    | 'agv-source-station' | 'agv-target-stations' | 'agv-max-speed' | 'agv-angle'
    | 'agv-confirmed' | 'agv-auto-refresh' ? HTMLInputElement :
  Id extends 'confirmation' | 'manual-write-address-label' | 'auto-refresh-option'
    | 'agv-confirmation' | 'agv-auto-refresh-option' ? HTMLLabelElement :
  Id extends 'manual-write-type' | 'manual-write-bool' | 'agv-method' ? HTMLSelectElement :
  HTMLElement;

export type TaskControl<Id extends string> =
  Id extends 'preview-open' ? HTMLAnchorElement :
  Id extends 'refresh-feedback' | 'robot-connect' | 'robot-reconnect' | 'robot-disconnect'
    | 'robot-save' | 'robot-pause' | 'robot-resume' | 'robot-stop' | 'robot-clear-errors'
    | 'robot-set-speed' | 'agv-connect' | 'agv-reconnect' | 'agv-disconnect' | 'agv-save'
    | 'preview-toggle' | 'program-submit' | 'queue-recover' | 'queue-toggle' ? HTMLButtonElement :
  Id extends 'queue-history' | 'request-details' ? HTMLDetailsElement :
  Id extends 'robot-endpoint-form' | 'robot-control-form' | 'agv-endpoint-form' | 'program-form' ? HTMLFormElement :
  Id extends 'robot-speed' | 'program-force-calibration' | 'program-confirm' ? HTMLInputElement :
  Id extends 'calibration-field' ? HTMLLabelElement :
  Id extends 'program-id' | 'plate-id' | 'power-action' | 'program-int3' ? HTMLSelectElement :
  HTMLElement;

export type HistoryControl<Id extends string> =
  Id extends 'reload' | 'export' | 'search' | 'clearFilters' | 'remove' | 'setup' | 'prev' | 'next'
    | 'keep' | 'destroy' | 'cancel' | 'save' ? HTMLButtonElement :
  Id extends 'deleteDialog' | 'setupDialog' ? HTMLDialogElement :
  Id extends 'filter' | 'deleteForm' ? HTMLFormElement :
  Id extends 'startAt' | 'endAt' | 'adminKey' | 'deleteCount' | 'stations' ? HTMLInputElement :
  Id extends 'station' ? HTMLSelectElement :
  HTMLElement;

export type ToolControl<Id extends string> =
  Id extends 'debug-link' | 'history' ? HTMLAnchorElement :
  Id extends 'save' | 'reconnect' | 'disconnect' | 'reset' | 'prepare' | 'open' | 'setup-control'
    | 'inspect' | 'switch' | 'switch_io' | 'halt' | 'pickup' | 'pickup-stop' | 'tighten'
    | 'use-current' | 'loosen' | 'free' | 'resetFault' | 'auto-save' | 'close' | 'read'
    | 'configure' | 'factory' | 'auto-enable' | 'auto-disable' | 'auto-return' | 'cancel'
    | 'execute' ? HTMLButtonElement :
  Id extends 'io' | 'editor' ? HTMLDetailsElement :
  Id extends 'confirmBox' ? HTMLDialogElement :
  Id extends 'fields' ? HTMLFieldSetElement :
  Id extends 'settings' | 'pickup-settings' | 'entry-form' | 'parameters' | 'recipe' ? HTMLFormElement :
  Id extends 'host' | 'port' | 'unit' | 'connect_ms' | 'response_ms' | 'idle_ms' | 'poll_ms'
    | 'manual' | 'min' | 'max' | 'max-rpm' | 'pickup-speed' | 'pickup-limit' | 'pickup-ms'
    | 'entry-on' | 'entry-speed' | 'entry-angle' | 'entry-limit' | 'target' | 'target-angle'
    | 'speed' | 'duration' | 'auto-pickup' | 'auto-timeout' | 'proof' ? HTMLInputElement :
  Id extends 'task-picker' | 'free-label' | 'danger' ? HTMLLabelElement :
  Id extends 'task' ? HTMLSelectElement :
  HTMLElement;

export type PreviewControl<Id extends string> =
  Id extends 'rescan-btn' ? HTMLButtonElement :
  Id extends 'g-rgb' | 'g-depth' | 'g-ir' ? HTMLInputElement :
  HTMLElement;

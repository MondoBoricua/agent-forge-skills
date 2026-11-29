/**
 * Human-readable `show --text` rendering (Spanish literal output).
 */

export function renderShowText(contract) {
  return [
    `tarea: ${contract.task_id}`,
    `estado: ${contract.status} (revisión ${contract.revision})`,
    `objetivo: ${contract.objective}`,
    `coordinador: ${contract.coordinator_agent} · ejecutor: ${contract.executor_agent}`,
    `resultado: ${contract.result_path || '(sin ruta)'}`,
  ].join('\n');
}

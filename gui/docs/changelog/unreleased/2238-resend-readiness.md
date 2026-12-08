## Fixed

- Re-check resource readiness before resending an uncertain job submission in
  Tools, DNA-test export, guided Convert, and alternate-output recovery,
  blocking replay with the normal readiness message and install/repair action
  while keeping the original job ID, settings, and job lookup available.

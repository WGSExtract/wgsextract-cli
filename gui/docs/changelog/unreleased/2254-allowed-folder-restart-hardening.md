## Fixed

- Changing allowed folders no longer restarts the job server in the middle of
  a Library comparison, while a Classic, Reference or Tools action is still
  reading its result, or while a submission is reaching the server after the
  page closed. The restart also waits until every helper process has exited.
  If folder changes delay Verify conversion, Move original or a conversion
  before it starts, you can try again.

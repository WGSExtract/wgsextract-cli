(AI): 11 high-severity bugs in Go daemon routes and viewer, found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `daemon/internal/server/job_server_action.go:235` A lost submission response can cause the same job to run upstream and locally.
   - Trigger: An upstream action is accepted but its response misses the submission deadline while the parent request remains live.
   - Impact: The dispatch returns unhandled and RunAction executes the same operation locally, potentially overwriting concurrent outputs.
2. `daemon/internal/server/routes_data_catalog.go:27` Catalog refresh can use a stale update-check preference.
   - Trigger: Disable startup update checks during catalog refresh runtime detection while leaving network mode full.
   - Impact: The launch still passes --allow-update-checks and can make a network request after the preference was withdrawn.
3. `daemon/internal/server/routes_desktop.go:2282` Large positive working-copy settings can be persisted as a negative integer.
   - Trigger: Save working_copy_idle_hours of 1e20 through the Next settings route with the correct config path and target.
   - Impact: Validation accepts the value but converting it to int64 corrupts the persisted setting and can produce a negative number.
4. `daemon/internal/server/routes_next_references.go:701` Folder creation does not stay confined to the tree it validated.
   - Trigger: The filesystem tree changes during a confirmed reference-folder creation after the target list was validated.
   - Impact: The subsequent path-based creation can affect a different tree from the one the user confirmed.
5. `daemon/internal/server/server.go:994` The bundle generation check does not protect workspace publication.
   - Trigger: Pause managed action startup after its manager check, then let a bundle switch stop the child and clear the workspace before draining that action.
   - Impact: Startup can reinstall the stopped child’s address and token after the clear, leaving later requests pointed at a dead or reused port.
6. `daemon/internal/server/server.go:1185` The generation guard is released before publishing state.
   - Trigger: Pause a no-restart allowed-roots apply after its generation check, change workspace, and finish a newer roots removal before resuming the old apply.
   - Impact: The old apply can restore removed roots in the shared native managers because it runs outside the restart lock and releases workspaceMu before publishing.
7. `daemon/internal/server/workspace_move.go:630` Workspace relocation patches bundle state with a stale whole-document snapshot.
   - Trigger: During workspace relocation a concurrent bundle-state request appends a finished job after the move reads state but before it takes the settings lock.
   - Impact: The relocated snapshot contains the old jobHistory array, which the default patch branch assigns over the newly committed history.
8. `daemon/internal/server/workspace_move.go:740` Folder move checks the expected config value before acquiring its write lock.
   - Trigger: Another settings writer saves B after the move validates A but before it finishes transferring A to C.
   - Impact: The locked reread unconditionally writes C over B, losing the intervening preference.
9. `daemon/internal/viewer/cfasta.go:271` Truncated consensus sequence can be reported as a successful full window.
   - Trigger: Open a plain cFASTA truncated to four bases with a stale eight-base FAI entry and request [0,8) through the viewer.
   - Impact: The plain reader clips at EOF and the viewer returns a successful eight-base interval containing only four symbols.
10. `daemon/internal/viewer/cfasta.go:639` Insertion sequence read failures silently erase insertions from successful responses.
   - Trigger: Request a compressed consensus slice with a readable insertion anchor and an indexed insertion in a different, damaged BGZF block.
   - Impact: The insertion read error is discarded and the successful response silently omits the indexed allele sequence.
11. `daemon/internal/viewer/remote.go:265` Concurrent forget and import can make memory and disk disagree.
   - Trigger: Pause remote forget after its stateMu unlock and complete a new import with a different request ID before forget acquires opMu.
   - Impact: Forget removes the newly committed config while memory still reports it active, losing the replacement on restart.
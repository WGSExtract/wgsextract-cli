## Fixed

- A lost reply from the job server no longer starts a second copy of the job on this computer. Switching bundles no longer reconnects to a stopped job server.
- Catalog refresh respects changes to the update preference made while the app checks for the analysis tools.
- Working copy settings reject values too large to save instead of storing negative numbers.
- Creating reference folders uses the workspace you confirmed. Switching workspaces no longer restores removed folder permissions.
- Moving a workspace keeps jobs that finish during the move. Moving a configured folder no longer overwrites a concurrent settings change, and the app restores the folder if saving fails.
- The viewer reports incomplete consensus sequences and unreadable insertions instead of showing partial results.
- Forgetting a remote viewer connection no longer deletes a replacement saved at the same time.

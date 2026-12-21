import type { ResourceSelection } from "./api.ts";

export interface ResourceActionFeedback {
  message: string;
  error: string;
  job?: string;
}

export interface ResourceRemovalConfirmation {
  label: string;
  selection: ResourceSelection;
  run: () => void;
}

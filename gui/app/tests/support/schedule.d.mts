export type Hold = (label: string) => Promise<void>;

export type ScheduleOutcome<V = unknown> =
  | { status: "fulfilled"; value: V }
  | { status: "rejected"; reason: unknown };

export type ScheduleOperations = Record<string, () => unknown>;

export type ScheduleOutcomes<T extends ScheduleOperations> = {
  [K in keyof T]: ScheduleOutcome<Awaited<ReturnType<T[K]>>>;
};

export interface SchedulePlan<T extends ScheduleOperations> {
  operations: T;
  check?: (outcomes: ScheduleOutcomes<NoInfer<T>>, trace: readonly string[]) => void | Promise<void>;
}

export type ScheduleScenario<T extends ScheduleOperations> = (context: {
  hold: Hold;
}) => SchedulePlan<T> | Promise<SchedulePlan<T>>;

export interface ScheduleOptions {
  sameTick?: boolean;
  maxSchedules?: number;
}

export function exploreSchedules<T extends ScheduleOperations>(
  scenario: ScheduleScenario<T>,
  options?: ScheduleOptions
): Promise<number>;

/**
 * Browser-side vocabulary reserved for the technician experience.
 * The deterministic core owns the source contracts; this file is only a scaffold.
 */
export type SyntheticVehicleId = `SYN-${string}`;

export type ObservationAvailability = "current" | "stale";

export interface SyntheticReportSummary {
  vehicleId: SyntheticVehicleId;
  reportedStage: string;
  availability: ObservationAvailability;
}


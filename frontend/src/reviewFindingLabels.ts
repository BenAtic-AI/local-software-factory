/** Presentation only: recorded severities remain the workflow contract. */
export function reviewFindingLabel(severity: "blocking" | "warning" | "info"): string {
  return { blocking: "Correction required", warning: "Advisory", info: "Information" }[severity];
}

export const reviewFindingGuidance = "Correction required marks approval-blocking findings; Advisory and Information do not themselves block approval. Labels reflect recorded severity, including earlier reviews.";

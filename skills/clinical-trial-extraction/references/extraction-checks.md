# Arithmetic and Consistency Checks

Run these checks before returning an extraction record:

- **Arm totals**: analyzed arm sizes should sum to the reported analyzed total;
  randomized arm sizes should sum to the randomized total. If they do not,
  record a discrepancy instead of adjusting the numbers.
- **Percentages**: for binary outcomes, check that event counts divided by arm
  size reproduce the reported percentage within rounding.
- **Effect direction**: verify that a risk ratio or hazard ratio below 1.0 is
  described consistently as lower risk only when the event is undesirable.
- **Confidence intervals**: the point estimate should lie inside its interval.
  A ratio interval must be positive; a hazard ratio interval cannot include
  negative values.
- **Time points**: distinguish fixed time points from event-driven analyses and
  keep the label attached to the effect estimate.
- **Population labels**: keep intention-to-treat, modified intention-to-treat,
  per-protocol, and safety populations distinct.

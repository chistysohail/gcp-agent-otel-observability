using ScadaGateway.Models;

namespace ScadaGateway.Resilience;

/// <summary>
/// Deterministic, zero-dependency OSHA 1910.147 Lockout/Tagout fallback engine executed
/// locally in .NET 10 whenever the Python/Gemini AI service is unavailable or times out.
/// Guarantees OT read-only safety and prevents an AI outage from halting plant triage.
/// </summary>
public static class DeterministicFallbackEngine
{
    public const string LotoStandard = "OSHA 1910.147";

    public static DeterministicLotoChecklist BuildChecklist(
        AlarmTriageRequest request,
        string normalizedSeverity,
        string fallbackReason)
    {
        var assetKey = request.AssetId.Trim().ToUpperInvariant();
        var priority = normalizedSeverity is "CRITICAL" or "HIGH"
            ? "P1-IMMEDIATE"
            : "P2-URGENT";

        return assetKey switch
        {
            "PUMP-01" => new DeterministicLotoChecklist
            {
                LotoStandard = LotoStandard,
                LotoSopId = "LOTO-PUMP-01-OSHA-1910.147",
                AssetId = assetKey,
                TriagePriority = priority,
                RequiresHumanApproval = true,
                FallbackReason = fallbackReason,
                IsolationDeviceIds = ["MCC-BAY-A-BKR-01", "MOV-CW-101A", "MOV-CW-102A"],
                ChecklistSteps =
                [
                    "1. Notify PLANT control room supervisor; maintain strict OT read-only mode (no remote PLC writes).",
                    "2. Electrical Isolation: Open, lock, and tag 480V motor circuit breaker MCC-BAY-A-BKR-01; verify zero voltage (Live-Dead-Live).",
                    "3. Hydraulic Suction Isolation: Close, lock, and tag cooling water suction motor-operated valve MOV-CW-101A.",
                    "4. Hydraulic Discharge Isolation: Close, lock, and tag cooling water discharge motor-operated valve MOV-CW-102A.",
                    "5. Verify zero stored energy (0 bar casing pressure, shaft stationary) before authorizing physical inspection of PUMP-01."
                ],
                PpeRequired = ["Arc-flash Class 2", "Safety glasses", "Heat-resistant gloves"]
            },
            "COMPRESSOR-03" => new DeterministicLotoChecklist
            {
                LotoStandard = LotoStandard,
                LotoSopId = "LOTO-COMPRESSOR-03-OSHA-1910.147",
                AssetId = assetKey,
                TriagePriority = priority,
                RequiresHumanApproval = true,
                FallbackReason = fallbackReason,
                IsolationDeviceIds = ["MCC-BAY-C-BKR-03", "MOV-IA-301", "PSV-301"],
                ChecklistSteps =
                [
                    "1. Notify PLANT control room supervisor; maintain strict OT read-only mode (no remote PLC writes).",
                    "2. Electrical Isolation: Open, lock, and tag main disconnect breaker MCC-BAY-C-BKR-03; verify zero voltage (Live-Dead-Live).",
                    "3. Process Air Isolation: Close, lock, and tag instrument air discharge isolation valve MOV-IA-301.",
                    "4. Pressure Relief Verification: Confirm relief path and depressurization via safety relief valve PSV-301 (0 bar gauge).",
                    "5. Verify zero stored pneumatic and thermal energy before authorizing physical inspection of COMPRESSOR-03."
                ],
                PpeRequired = ["Arc-flash Class 2", "Hearing protection", "Safety glasses"]
            },
            _ => new DeterministicLotoChecklist
            {
                LotoStandard = LotoStandard,
                LotoSopId = $"LOTO-{assetKey}-OSHA-1910.147",
                AssetId = assetKey,
                TriagePriority = priority,
                RequiresHumanApproval = true,
                FallbackReason = fallbackReason,
                IsolationDeviceIds = [$"MCC-LOCAL-{assetKey}", $"ISO-VALVE-{assetKey}"],
                ChecklistSteps =
                [
                    $"1. Notify {request.PlantId} control room supervisor; maintain strict OT read-only mode (no remote PLC writes).",
                    $"2. De-energize, lock, and tag electrical source MCC-LOCAL-{assetKey} per OSHA 1910.147.",
                    $"3. Isolate process line at ISO-VALVE-{assetKey} and verify zero stored energy before field intervention."
                ],
                PpeRequired = ["Safety glasses", "Hard hat", "Insulated gloves"]
            }
        };
    }
}

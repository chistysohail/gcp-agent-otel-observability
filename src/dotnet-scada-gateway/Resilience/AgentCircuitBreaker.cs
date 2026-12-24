namespace ScadaGateway.Resilience;

public enum CircuitBreakerState
{
    Closed,
    Open,
    HalfOpen
}

/// <summary>
/// Lightweight, thread-safe circuit breaker for calls from the .NET 10 SCADA Gateway
/// to the Python/Gemini AI triage service.
/// </summary>
public sealed class AgentCircuitBreaker
{
    private readonly object _lock = new();
    private readonly int _failureThreshold;
    private readonly TimeSpan _openDuration;
    private readonly Func<DateTimeOffset> _clock;

    private int _consecutiveFailures;
    private DateTimeOffset? _openedUntilUtc;
    private CircuitBreakerState _state = CircuitBreakerState.Closed;

    public AgentCircuitBreaker(
        int failureThreshold = 3,
        TimeSpan? openDuration = null,
        Func<DateTimeOffset>? clock = null)
    {
        _failureThreshold = Math.Max(1, failureThreshold);
        _openDuration = openDuration ?? TimeSpan.FromSeconds(30);
        _clock = clock ?? (() => DateTimeOffset.UtcNow);
    }

    public string CurrentStateName
    {
        get
        {
            lock (_lock)
            {
                RefreshStateLocked();
                return FormatState(_state);
            }
        }
    }

    public int ConsecutiveFailures
    {
        get
        {
            lock (_lock)
            {
                return _consecutiveFailures;
            }
        }
    }

    public bool TryAllowRequest(out string stateName)
    {
        lock (_lock)
        {
            RefreshStateLocked();
            stateName = FormatState(_state);
            return _state != CircuitBreakerState.Open;
        }
    }

    public string RecordSuccess()
    {
        lock (_lock)
        {
            _consecutiveFailures = 0;
            _openedUntilUtc = null;
            _state = CircuitBreakerState.Closed;
            return FormatState(_state);
        }
    }

    public string RecordFailure()
    {
        lock (_lock)
        {
            _consecutiveFailures++;
            if (_state == CircuitBreakerState.HalfOpen || _consecutiveFailures >= _failureThreshold)
            {
                _state = CircuitBreakerState.Open;
                _openedUntilUtc = _clock().Add(_openDuration);
            }
            return FormatState(_state);
        }
    }

    private void RefreshStateLocked()
    {
        if (_state == CircuitBreakerState.Open &&
            _openedUntilUtc.HasValue &&
            _clock() >= _openedUntilUtc.Value)
        {
            _state = CircuitBreakerState.HalfOpen;
        }
    }

    private static string FormatState(CircuitBreakerState state) => state switch
    {
        CircuitBreakerState.Closed => "closed",
        CircuitBreakerState.Open => "open",
        CircuitBreakerState.HalfOpen => "half_open",
        _ => "closed"
    };
}

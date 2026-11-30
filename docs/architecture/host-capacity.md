# Host capacity (P02)

`HostCapacityController` converts sampled host memory, CPU and disk data into
the resource vector accepted by `AdmissionScheduler`. The host calls
`on_admission`, `on_completion` and `busy_tick` as needed. The controller
shares one in-flight probe among callers, including when a waiter cancels.

The macOS sampler uses fixed, read-only `sysctl` and `vm_stat` invocations in a
worker thread. CPU availability and disk free space use standard-library
interfaces. Memory and pressure on other platforms are unknown unless the
host supplies a verified sampler with effective platform or container limits.

The default policy subtracts memory headroom and an emergency reserve, keeps
one lightweight execution slot when memory is unknown, and withholds capacity
for memory-heavy work until there is a fresh measurement. Critical pressure
stops new admission. A sustained recovery interval lowers pressure controls
without taking resources away from leases already granted. These limits are
configurable prototype values.

Provider and worker concurrency are separate, trusted host-configuration
ceilings (`provider_request_cap`, `worker_slot_cap`). Both default to zero
because neither provider nor worker availability can be inferred from host
measurements. When configured, provider requests stay available for
lightweight work through unknown/stale memory and warning pressure but drop to
zero under critical pressure. Worker slots additionally require a fresh memory
measurement, are limited to at most one under warning pressure, and drop to
zero when memory is unknown/stale or pressure is critical. A reduced cap only
affects future grants; leases already held are never reclaimed.

Sampling and pressure feedback still need to be wired into the runtime host.
Tests use fixed measurements and a controlled clock. The built-in memory
probe has been exercised on macOS.

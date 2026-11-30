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

Sampling and pressure feedback still need to be wired into the runtime host.
Tests use fixed measurements and a controlled clock. The built-in memory
probe has been exercised on macOS.

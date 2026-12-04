# Architecture benchmark fixture

The domain layer must remain independent from infrastructure and delivery adapters. Persistence orchestration belongs in an application service that depends on domain logic, and moving that responsibility must preserve the observable order-creation result and persistence call. Acceptance tests check both dependency direction and retained behavior.

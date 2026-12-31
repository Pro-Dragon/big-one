# Rust Ownership, Concurrency, and Error Handling
Every value in Rust has a single owner; passing a value moves ownership unless you borrow it via an immutable reference `&T` or exclusive mutable reference `&mut T`. Lifetimes ensure references never outlive the data they point to.
Share read-write state across threads with `Arc<Mutex<T>>`. Never hold a `std::sync::Mutex` lock guard across an `.await` point or slow disk I/O call. Prefer explicit `Result<T, E>` and `Option<T>` handling with `?` rather than calling `unwrap()` in production code.

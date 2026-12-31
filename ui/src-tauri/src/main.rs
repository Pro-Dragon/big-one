// Prevents an extra console window from appearing in Windows release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    big_one_ui_lib::run();
}


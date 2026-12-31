fn main() {
    // The app's own commands need a permission, which only the start page's
    // capability grants: the daemon's web screen can move the window, nothing more.
    tauri_build::try_build(
        tauri_build::Attributes::new()
            .app_manifest(tauri_build::AppManifest::new().commands(&["connect", "start_daemon"])),
    )
    .expect("failed to run the Tauri build script");
}

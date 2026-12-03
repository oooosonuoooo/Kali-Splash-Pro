# Optional personalization

Kali Splash Pro uses a separate **Personalization** section for system appearance,
wallpaper playback and the Xfce screensaver. Each action is independent of login
playback.

## Bootloader, boot splash, greeter and lock appearance

```sh
kali-splash-pro system-theme plan "$PWD/grub-stage" grub
kali-splash-pro system-theme stage "$PWD/grub-stage" grub --top '#111827' --bottom '#25364f'
kali-splash-pro system-theme restore "$PWD/grub-stage" BACKUP_ID
```

The offline formats are `grub`, `plymouth`, `lightdm-gtk` and `xfce-lock`.
The stage takes a private, empty directory or an existing application staging
directory. Files are structured for the destination system with a manifest of
paths and hashes. The application tracks backups within the staging directory.
This command never applies host changes or calls a bootloader, initramfs,
greeter or authentication installer. Review changes in an isolated test system
before deploying them.

- GRUB produces a native `gfxmenu` theme, a bounded PNG background, and
  a snippet setting `GRUB_THEME`. Its two-entry test menu rendered inside a
  disposable UEFI QEMU guest using the generated PNG.
- Plymouth produces a descriptor and script with native boot, prompt, and message
  callbacks. Review integration against your release, initramfs tooling and any
  disk encryption prompt requirements.
- LightDM GTK Greeter produces a background and an appearance-only drop-in.
  The settings belong to `lightdm-gtk-greeter`, rather than every LightDM greeter.
- Xfce’s lock screen reads the selected desktop wallpaper. The Xfce generator
  produces a native PNG and instructions for choosing it in Xfce’s desktop
  preferences. This also changes the desktop wallpaper if you apply it in Xfce.

References: [GRUB theme format](https://www.gnu.org/software/grub/manual/grub/html_node/Theme-file-format.html),
[LightDM GTK Greeter configuration](https://github.com/Xubuntu/lightdm-gtk-greeter/blob/master/data/lightdm-gtk-greeter.conf),
[Xfce lock background source](https://github.com/xfce-mirror/xfce4-screensaver/blob/master/src/gs-lock-plug.c).

## Animated wallpaper

```sh
kali-splash-pro wallpaper status
kali-splash-pro wallpaper start local-video.mp4 --monitor DVI-D-0
kali-splash-pro wallpaper stop
```

The muted wallpaper uses an X11 desktop-layer window on supported Xfwm4
sessions and requests input transparency through X Shape. An isolated test
verified stacking, unchanged foreground focus, looping and cleanup. Click
delivery through the wallpaper remains unverified. Xfdesktop must have desktop icons disabled before the
wallpaper can use that desktop surface. Change that preference explicitly if
you want the wallpaper to cover the background. If a compositor cannot place
a wallpaper in a native background layer, the app reports that it is unsupported.
Use `--allow-software` to permit CPU playback for a wallpaper explicitly.

## Xfce video screensaver

The Debian and RPM packages include an optional Xfce engine entry. The portable
archive includes the configuration command, while Xfce requires the system
engine to reside in its trusted engine directory.

1. Assign a local clip with `kali-splash-pro screensaver set FILE` or in
   **Personalization**.
2. Open Xfce Screensaver Preferences and select **Kali Splash Pro** as the
   screensaver theme. Leave the locker’s security settings as configured.
3. Use the native preview to confirm that the video renders. Clear the clip
   with `kali-splash-pro screensaver clear` and select a different native theme
   in Xfce whenever you want to disable it.

The video stays inside Xfce’s X11 screensaver window. Xfce owns idle activation,
input, the native unlock dialog and authentication. The adapter rejects direct
render invocations outside Xfce and leaves idle-inhibition and locking controls
alone. X11 is required for the embedding contract used in this release.
[Xfce Screensaver documentation](https://docs.xfce.org/apps/xfce4-screensaver/start)

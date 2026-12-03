Name:           kali-splash-pro
Version:        %{app_version}
Release:        1%{?dist}
Summary:        Hardware-accelerated desktop video splash manager
License:        MIT
URL:            https://github.com/oooosonuoooo/Kali-Splash-Pro
Source0:        %{name}-%{version}-linux.tar.gz
Source1:        %{name}.desktop
Source2:        %{name}
Source3:        xfce-%{name}.desktop
BuildArch:      noarch
Requires:       python3 >= 3.11
Requires:       /usr/bin/ffmpeg
Requires:       /usr/bin/ffprobe
Requires:       /usr/bin/mpv
Recommends:     python3-tkinter
Recommends:     /usr/bin/xrandr

%description
Kali Splash Pro manages video playback at graphical login, with hardware
decoding checks, monitor assignments and an offline optimization cache.

%prep
%setup -q -n %{name}-%{version}-linux

%build

%install
install -dm 755 "%{buildroot}%{_prefix}/lib/%{name}"
cp -a kali_splash "%{buildroot}%{_prefix}/lib/%{name}/"
install -Dm 755 "tools/%{name}" "%{buildroot}%{_bindir}/%{name}"
install -Dm 644 "%{SOURCE1}" "%{buildroot}%{_datadir}/applications/%{name}.desktop"
install -Dm 644 "tools/%{name}.svg" "%{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg"
install -Dm 755 "%{SOURCE2}" "%{buildroot}%{_libexecdir}/xfce4-screensaver/%{name}"
install -Dm 644 "%{SOURCE3}" "%{buildroot}%{_datadir}/applications/screensavers/xfce-%{name}.desktop"

%files
%license LICENSE
%doc README.md CHANGELOG.md
%{_prefix}/lib/%{name}
%{_bindir}/%{name}
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg
%{_libexecdir}/xfce4-screensaver/%{name}
%{_datadir}/applications/screensavers/xfce-%{name}.desktop

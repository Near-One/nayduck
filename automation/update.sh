#!/bin/sh

set -eu

only_frontend=false
branch=origin/master

for arg; do
	case $arg in
	--frontend-only|--front-end-only)
		only_frontend=true
        ;;
    --branch=*)
        branch=remotes/origin/$( echo $arg |awk -F'=' '{print $2}' )
        echo "Will be using code from branch: $branch" >&2
        ;;
	*)
		echo "$0: unknown argument: $arg" >&2
		exit 1
	esac
done

services="$(systemctl list-unit-files -tservice --state=enabled 'nayduck-*' |
                sed -ne 's/\.service.*$//p')"

has_service() {
	echo "$services" | grep -Fq "$1"
}

has_ui=false
if has_service nayduck-ui; then
	has_ui=true
elif $only_frontend; then
	echo 'No front end running; nothing to do'
	exit 0
fi

sudo -u nayduck /bin/sh -c "
	set -eux
	cd ~/nayduck
	git remote update --prune
	git reset --hard $branch
	if ! $only_frontend; then
		python3 -m pip install --no-warn-script-location -U pip
		python3 -m pip install --no-warn-script-location -U -r requirements.txt
	fi
	if $has_ui; then
		cd frontend
		npm install -U
		# react-scripts 3 builds with webpack 4, which hashes with MD4.
		# OpenSSL 3 (Node 17 and newer) allows MD4 only with this option.
		NODE_OPTIONS=--openssl-legacy-provider npm run build
	fi
"

if $only_frontend; then
	exit 0
fi

# setup-host.sh installs unit files only once; keep them in sync with the repo.
for service in nayduck-ui nayduck-builder nayduck-worker; do
	if has_service "$service"; then
		sudo install -m 644 -t /etc/systemd/system/ -- \
			"/home/nayduck/nayduck/systemd/$service.service"
	fi
done
sudo systemctl daemon-reload

for service in nayduck-ui nayduck-builder nayduck-worker; do
	if has_service "$service"; then
		sudo systemctl restart "$service"
	fi
done

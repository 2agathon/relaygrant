param([Parameter(Mandatory)][string]$Hysteria, [ValidateSet('isolated_nodes','node_restart','scoped_nodes')][string]$Suite='scoped_nodes', [string]$Image='relaygrant-local-systemd:check')
$ErrorActionPreference='Stop'
$PSNativeCommandUseErrorActionPreference=$true
$repo = Split-Path $PSScriptRoot
$lab = 'relaygrant-run-'+[guid]::NewGuid().ToString('N').Substring(0,12)
$build = Join-Path ([IO.Path]::GetTempPath()) ($lab+'.test')
Push-Location $repo
try {
    $oldOS=$env:GOOS
    $oldArch=$env:GOARCH
    $oldCgo=$env:CGO_ENABLED
    try {
        $env:GOOS='linux'
        $env:GOARCH='amd64'
        $env:CGO_ENABLED='0'
        go test -c -o $build .
        if($LASTEXITCODE) {throw "构建隔离夹具失败"}
    } finally {
        $env:GOOS=$oldOS
        $env:GOARCH=$oldArch
        $env:CGO_ENABLED=$oldCgo
    }
    docker run -d --pull=never --name $lab --network none --cap-add SYS_ADMIN --cgroupns private --tmpfs /run --tmpfs /tmp $Image /bin/sh -c 'mount -o remount,rw /sys/fs/cgroup && exec /sbin/init --log-target=console' | Out-Null
    $ready=$false
    foreach($i in 1..30) {
        $status = docker exec $lab sh -c 'systemctl is-system-running 2>/dev/null || true'
        if ($status -in @('running','degraded')) {$ready=$true;break}
        Start-Sleep -Milliseconds 500
    }
    if(!$ready){throw '隔离 systemd 未就绪'}
    docker exec $lab mkdir -p /opt/rg-lab
    $files = @{'node/agent.py'='agent.py'; 'deploy/relaygrant-grant@.service'='relaygrant-grant@.service'; 'deploy/relaygrant-node.service'='relaygrant-node.service'; 'tests/isolated_nodes.py'='isolated_nodes.py'}
    $files["tests/$Suite.py"]="$Suite.py"
    $files[$build]='controller.test'
    $files[$Hysteria]='hysteria'
    foreach($f in $files.Keys){docker cp $f ("${lab}:/opt/rg-lab/"+$files[$f]);if($LASTEXITCODE){throw '复制夹具失败'}}
    docker exec $lab chmod 755 /opt/rg-lab/controller.test /opt/rg-lab/hysteria
    docker exec $lab python3 -Bu "/opt/rg-lab/$Suite.py"
    if($LASTEXITCODE){throw "隔离验收未通过 $Suite"}
} finally {
    docker rm -f $lab | Out-Null
    if(Test-Path -LiteralPath $build){Remove-Item -LiteralPath $build}
    Pop-Location
}

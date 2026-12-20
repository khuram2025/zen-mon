import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AppWindow, Check, Copy, Download, ExternalLink, Package, Terminal } from 'lucide-react'
import { api } from '@/lib/api'
import { copyText } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Label } from '@/components/ui/Label'
import { Switch } from '@/components/ui/Switch'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs'
import { toast } from '@/components/ui/Toast'

// The appliance serves the packages published in its artifact store, the same
// ones Agent Fleet upgrades agents to, and works without internet access. The
// official download site is offered as well, and is the fallback when the
// appliance has no package of a flavour.
const APPLIANCE_BASE = '/api/v1/agents/packages/windows/latest'
const WEBSITE_BASE = 'https://zentryc.com/downloads/zenplus-agent/stable/'

// Two packages per release: server monitoring only, and server monitoring
// with the APM components. The APM package keeps the historical aliases.
const PACKAGES = [
  {
    key: 'core',
    title: 'Server monitoring',
    note: 'Recommended. Lightweight package for CPU, memory, disk, network, services and event logs.',
    exe: 'ZenPlusAgentCoreSetup-latest.exe',
    msi: 'ZenPlusAgentCore-latest.msi',
  },
  {
    key: 'full',
    title: 'Server monitoring + APM',
    note: 'Adds application performance monitoring for .NET, Java, Node.js and Python.',
    exe: 'ZenPlusAgentSetup-latest.exe',
    msi: 'ZenPlusAgent-latest.msi',
  },
] as const

// The Linux agent is built with every appliance release and served only by
// the appliance; the install script downloads, checks and installs it.
const LINUX_PACKAGE_URL = '/api/v1/agents/packages/linux/latest'
const DEFAULT_CA_PATH = '/root/zenplus-ca.pem'

function shellValue(value: string) {
  return `'${value.replace(/'/g, `'"'"'`)}'`
}

/** One-line Linux install: controller address only, optional private CA. */
export function linuxInstallCommand(origin: string, caFile?: string) {
  const controller = origin.replace(/\/$/, '')
  const script = shellValue(`${controller}/api/v1/agents/install.sh`)
  const ca = caFile?.trim()
  if (!ca) {
    return `curl -fsSL ${script} | sudo env ZENPLUS_CONTROLLER_URL=${shellValue(controller)} bash`
  }
  return `curl -fsSL --cacert ${shellValue(ca)} ${script} | sudo env ZENPLUS_CONTROLLER_URL=${shellValue(controller)} ZENPLUS_CONTROLLER_CA_FILE=${shellValue(ca)} bash`
}

interface PublishedPackage {
  platform: string
  version: string
  flavor?: 'core' | 'full'
  is_latest: boolean
}

export function DownloadAgentDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  // The official latest aliases may carry a several-hour cache lifetime.
  // Refresh the website URL each time this dialog opens.
  const downloadQuery = useMemo(() => `?download=${Date.now()}`, [open])
  const { data } = useQuery<{ items: PublishedPackage[] }>({
    queryKey: ['agent-packages'],
    queryFn: async () => (await api.get('/agent-fleet/packages')).data,
    enabled: open,
  })
  const [platform, setPlatform] = useState<'windows' | 'linux'>('windows')
  const latest = (os: string, flavor: string) => (data?.items ?? []).find(
    (p) => p.platform === os && p.is_latest && (p.flavor ?? 'full') === flavor,
  )?.version
  const applianceVersion = (flavor: string) => latest('windows', flavor)
  const linuxVersion = latest('linux', 'full')

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg w-[calc(100%_-_2rem)]">
        <DialogHeader>
          <DialogTitle>Download ZenPlus Agent</DialogTitle>
          <DialogDescription>
            {platform === 'windows'
              ? 'Choose server monitoring only, or add APM for servers that run applications you want to trace. You can add APM later by installing the APM package over the server-monitoring one.'
              : 'Run one command on the Linux server. It downloads the agent from this appliance, checks it and installs the zenplus-agent service.'}
          </DialogDescription>
        </DialogHeader>

        <Tabs value={platform} onValueChange={(v) => setPlatform(v as 'windows' | 'linux')}>
          <TabsList className="grid w-full grid-cols-2">
            <TabsTrigger value="windows"><AppWindow className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" /> Windows</TabsTrigger>
            <TabsTrigger value="linux"><Terminal className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" /> Linux</TabsTrigger>
          </TabsList>
        <TabsContent value="windows" className="space-y-4">
          {PACKAGES.map((pkg) => {
            const version = applianceVersion(pkg.key)
            return (
              <section key={pkg.key} className="space-y-2" aria-labelledby={`agent-package-${pkg.key}`}>
                <div>
                  <h3 id={`agent-package-${pkg.key}`} className="text-sm font-medium">
                    {pkg.title}
                    {version && <span className="ml-1.5 font-mono text-xs font-normal text-muted">v{version}</span>}
                  </h3>
                  <p className="text-xs text-muted">{pkg.note}</p>
                </div>
                {version ? (
                  <div className="grid grid-cols-2 gap-2">
                    <Button asChild variant={pkg.key === 'core' ? 'default' : 'outline'} className="w-full">
                      <a href={pkg.key === 'full' ? APPLIANCE_BASE : `${APPLIANCE_BASE}?flavor=${pkg.key}`} download>
                        <Download aria-hidden="true" /> Download from appliance
                      </a>
                    </Button>
                    <Button asChild variant="ghost" className="w-full">
                      <a href={`${WEBSITE_BASE}${pkg.msi}${downloadQuery}`} download referrerPolicy="no-referrer">
                        <ExternalLink aria-hidden="true" /> MSI from zentryc.com
                      </a>
                    </Button>
                  </div>
                ) : (
                  <div className="grid grid-cols-2 gap-2">
                    <Button asChild variant={pkg.key === 'core' ? 'default' : 'outline'} className="w-full">
                      <a href={`${WEBSITE_BASE}${pkg.exe}${downloadQuery}`} download referrerPolicy="no-referrer">
                        <Download aria-hidden="true" /> EXE
                      </a>
                    </Button>
                    <Button asChild variant="outline" className="w-full">
                      <a href={`${WEBSITE_BASE}${pkg.msi}${downloadQuery}`} download referrerPolicy="no-referrer">
                        <Package aria-hidden="true" /> MSI
                      </a>
                    </Button>
                  </div>
                )}
              </section>
            )
          })}
          <p className="text-xs text-muted">
            Packages are signed by Zentryc LLC. Agents installed from either
            source are upgraded from this appliance in Agent Fleet.
          </p>
        </TabsContent>
        <TabsContent value="linux">
          <LinuxAgent version={linuxVersion} />
        </TabsContent>
        </Tabs>
      </DialogContent>
    </Dialog>
  )
}

function LinuxAgent({ version }: { version?: string }) {
  const [privateCa, setPrivateCa] = useState(false)
  const [caPath, setCaPath] = useState(DEFAULT_CA_PATH)
  const [copied, setCopied] = useState(false)
  const command = linuxInstallCommand(window.location.origin, privateCa ? caPath : undefined)

  const copy = async () => {
    if (await copyText(command)) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } else {
      toast.error('Copy failed', 'Clipboard access was denied by the browser')
    }
  }

  if (!version) {
    return (
      <div className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-xs leading-relaxed text-muted">
        This appliance has no Linux agent package yet. It is installed with the
        next appliance update; then the install command appears here.
      </div>
    )
  }

  return (
    <div className="space-y-4">
      <section className="space-y-2" aria-labelledby="agent-package-linux">
        <div>
          <h3 id="agent-package-linux" className="text-sm font-medium">
            Server monitoring
            <span className="ml-1.5 font-mono text-xs font-normal text-muted">v{version}</span>
          </h3>
          <p className="text-xs text-muted">
            CPU, memory, disk, network, processes and systemd services. 64-bit
            x86 (amd64) servers with systemd. APM is available on Windows.
          </p>
        </div>
        <Label htmlFor="linux-agent-command">Run as a user with sudo</Label>
        <div className="flex items-start gap-2">
          <code
            id="linux-agent-command"
            className="min-w-0 flex-1 select-all break-all rounded-md border border-border bg-bg px-3 py-2 font-mono text-xs leading-relaxed text-text"
          >
            {command}
          </code>
          <Button size="sm" variant="outline" onClick={copy}>
            {copied ? <Check className="h-3.5 w-3.5 text-success" /> : <Copy className="h-3.5 w-3.5" />}
            {copied ? 'Copied' : 'Copy'}
          </Button>
        </div>
      </section>

      <div className="space-y-2 rounded-md border border-border p-3">
        <div className="flex items-center justify-between gap-3">
          <Label htmlFor="linux-agent-private-ca" className="text-xs font-medium">
            Appliance certificate is from a private or self-signed CA
          </Label>
          <Switch id="linux-agent-private-ca" checked={privateCa} onCheckedChange={setPrivateCa} />
        </div>
        {privateCa && (
          <div className="space-y-1.5">
            <Input
              aria-label="CA certificate path on the server"
              className="h-8 font-mono text-xs"
              value={caPath}
              onChange={(e) => setCaPath(e.target.value)}
            />
            <p className="text-xs leading-relaxed text-muted">
              Copy the CA certificate in PEM form to this path on the server first (for a
              self-signed appliance, the appliance&apos;s own certificate). Downloads and the agent
              both verify the appliance against it; TLS verification is never turned off.
            </p>
          </div>
        )}
      </div>

      <div className="grid grid-cols-2 gap-2">
        <Button asChild variant="ghost" className="w-full">
          <a href={LINUX_PACKAGE_URL} download>
            <Package aria-hidden="true" /> Package (.tar.gz)
          </a>
        </Button>
        <p className="self-center text-xs text-muted">
          For offline installs; instructions are in its README.
        </p>
      </div>

      <div className="rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs leading-relaxed text-muted">
        The server appears in <strong className="text-text">Agent Fleet</strong> as Pending
        authorization. Authorize it there to start monitoring. If the fleet shows
        <strong className="text-text"> Installer required</strong>, run this command once to enable upgrades.
        The stable ring updates automatically from signed appliance packages. Choose pinned
        to require an operator to trigger each upgrade. Only the agent service restarts.
        Remove with{' '}
        <code className="text-text">sudo /opt/zenplus-agent/zenplus-agent uninstall-service</code>.
      </div>
    </div>
  )
}

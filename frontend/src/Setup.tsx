import { Badge, Box, Button, Callout, Card, Checkbox, Flex, Text, TextField } from "@radix-ui/themes";
import { useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { ProviderIcon } from "./ProviderIcon";
import { formatTime, PROVIDER_NAME, useCatalogCooldown } from "./ui";
import { api } from "./api";
import type { AuthorizeResponse, ProviderAccount, StatusResponse, TestResponse } from "./types";

interface Notice {
  tone: "ok" | "err";
  text: string;
}

export function SetupPanel({
  status,
  reload,
  oauthNotice,
  selected,
}: {
  status: StatusResponse;
  reload: () => Promise<void>;
  oauthNotice: Notice | null;
  selected?: string;
}) {
  return (
    <Flex direction="column" gap="4">
      {oauthNotice && <NoticeView notice={oauthNotice} />}
      <div className="settings-intro">
        <h2>Music services</h2>
        <p>Choose a service to connect an account or check its connection.</p>
      </div>
      {status.provider_accounts.map(account => (
        <AccountSettings account={account} open={selected === account.provider} key={account.provider}>
          {account.provider === "spotify" ? (
            <SpotifyCard writeAccess={status.read_only_mode ? null : status.spotify_has_write_scopes} account={account}
              redirectUri={status.spotify_redirect_uri} scopes={status.spotify_scopes} reload={reload} />
          ) : <Text>This connector is not included.</Text>}
        </AccountSettings>
      ))}
      <Card><Button asChild variant="soft"><a href="#concerts">Configure concert sources & settings</a></Button></Card>
      {!status.counts.tracks && status.provider_accounts.some(account => account.auth_status === "connected") && (
        <Flex><Button asChild variant="soft"><a href="#audit">Go to library scan</a></Button></Flex>
      )}
    </Flex>
  );
}

function AccountSettings({ account, open, children }: { account: ProviderAccount; open: boolean; children: ReactNode }) {
  const cooldown = useCatalogCooldown(account.catalog_cooldown_until);
  const { provider, auth_status: state } = account;
  return (
    <Card className="account">
      <a className="account-link" href={open ? "#setup" : `#setup/${provider}`} aria-expanded={open}>
        <ProviderIcon provider={provider} size={40} />
        <div>
          <strong>{PROVIDER_NAME[provider]}</strong>
          <span className={`service-state ${state}`}>
            {provider !== "spotify" && import.meta.env.MODE !== "demo" ? "Not included" : state === "unconfigured" ? "Not connected" : state[0].toUpperCase() + state.slice(1)}
            {account.account_label && ` · ${account.account_label}`}
          </span>
        </div>
        <ChevronDown size={20} />
      </a>
      {cooldown && <Text as="p" color="amber" size="2" mt="3">Cooling down until {cooldown}</Text>}
      {account.last_error && <Text as="p" color="amber" size="2" mt="3">{account.last_error}</Text>}
      {open && <div className="account-body">
        <Text as="p" color="gray" size="2">
          {account.secrets.configured ? "Credentials stored on this server" : "No credentials stored"}
          {account.last_verified_at && ` · Last checked ${formatTime(account.last_verified_at)}`}
        </Text>
        {import.meta.env.MODE === "demo"
          ? <fieldset disabled><legend>Demo accounts are connected. Sign-in is disabled.</legend>{children}</fieldset>
          : children}
      </div>}
    </Card>
  );
}

function SpotifyCard({
  writeAccess,
  account,
  redirectUri,
  scopes,
  reload,
}: {
  account: ProviderAccount;
  writeAccess: boolean | null;
  redirectUri: string;
  scopes: string[];
  reload: () => Promise<void>;
}) {
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [clearTokens, setClearTokens] = useState(false);
  const [copied, setCopied] = useState(false);
  const form = useForm();

  async function save() {
    await form.run(async () => {
      await api("/api/setup/spotify/credentials", {
        method: "POST",
        body: JSON.stringify({ client_id: clientId, client_secret: clientSecret, clear_tokens: clearTokens }),
      });
      setClientSecret("");
      setClearTokens(false);
      await reload();
      return "Spotify app credentials saved locally.";
    });
  }

  async function connect() {
    await form.run(async () => {
      const body = await api<AuthorizeResponse>("/api/setup/spotify/authorize", { credentials: "same-origin" });
      window.location.href = body.url;
      return "Redirecting to Spotify…";
    });
  }

  async function test() {
    await form.run(async () => {
      const body = await api<TestResponse>("/api/setup/spotify/test", { method: "POST" });
      await reload();
      if (!body.ok) throw new Error(body.detail || "Spotify connection test failed.");
      return `Connected${body.account_label ? ` as ${body.account_label}` : ""}.`;
    });
  }

  return (
    <>
      <Text as="p" size="2" color="gray" my="3">
        {writeAccess === null ? "OAuth uses read-only scopes." : writeAccess ? "Write scopes granted." : "Re-authorize Spotify to enable live sync."} Register this redirect URI on the Spotify app, exactly.
      </Text>
      <Flex gap="2" align="end">
        <Box style={{ flex: 1 }}>
          <Text size="1" color="gray">Redirect URI</Text>
          <TextField.Root aria-label="Redirect URI" readOnly value={redirectUri} />
        </Box>
        <Button
          variant="soft"
          onClick={() => {
            void navigator.clipboard.writeText(redirectUri).then(
              () => {
                setCopied(true);
                window.setTimeout(() => setCopied(false), 1500);
              },
              () => setCopied(false),
            );
          }}
        >
          {copied ? "Copied" : "Copy"}
        </Button>
      </Flex>
      <Flex gap="2" wrap="wrap" my="3">
        {scopes.map((scope) => (
          <Badge key={scope} variant="soft">
            {scope}
          </Badge>
        ))}
      </Flex>
      <Flex gap="3" wrap="wrap">
        <Box style={{ flex: 1, minWidth: 200 }}>
          <Text size="1" color="gray">Client ID</Text>
          <TextField.Root
            aria-label="Client ID"
            value={clientId}
            autoComplete="off"
            placeholder={account.secrets.client_id_preview || "Paste client ID"}
            onChange={(event) => setClientId(event.target.value)}
          />
        </Box>
        <Box style={{ flex: 1, minWidth: 200 }}>
          <Text size="1" color="gray">Client secret</Text>
          <TextField.Root
            type="password"
            aria-label="Client secret"
            value={clientSecret}
            autoComplete="off"
            onChange={(event) => setClientSecret(event.target.value)}
          />
        </Box>
      </Flex>
      <Text as="label" size="2" mt="3">
        <Flex align="center" gap="2">
          <Checkbox checked={clearTokens} onCheckedChange={(checked) => setClearTokens(checked === true)} />
          Clear saved refresh token when saving
        </Flex>
      </Text>
      <Actions
        pending={form.pending}
        message={form.message}
        onSave={() => void save()}
        onTest={() => void test()}
        onClear={() => void clearProvider("spotify", "Spotify", reload, form)}
        extra={
          <Button variant="soft" disabled={form.pending} onClick={() => void connect()}>
            {writeAccess === null ? "Connect via read-only OAuth" : "Authorize with write scopes"}
          </Button>
        }
      />
    </>
  );
}

function Actions({
  pending,
  message,
  onSave,
  onTest,
  onClear,
  extra,
  clearLabel = "Clear",
}: {
  pending: boolean;
  message: Notice | null;
  onSave: () => void;
  onTest: () => void;
  onClear: () => void;
  extra?: ReactNode;
  clearLabel?: string;
}) {
  return (
    <Box mt="3">
      <Flex gap="2" wrap="wrap">
        <Button disabled={pending} onClick={onSave}>
          Save
        </Button>
        {extra}
        <Button variant="soft" disabled={pending} onClick={onTest}>
          Test
        </Button>
        <Button variant="soft" color="red" disabled={pending} onClick={onClear}>
          {clearLabel}
        </Button>
      </Flex>
      {message ? <Box mt="3"><NoticeView notice={message} /></Box> : null}
    </Box>
  );
}

function NoticeView({ notice }: { notice: Notice }) {
  return (
    <Callout.Root color={notice.tone === "ok" ? "green" : "red"}>
      <Callout.Text>{notice.text}</Callout.Text>
    </Callout.Root>
  );
}

function useForm() {
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState<Notice | null>(null);

  async function run(action: () => Promise<string>) {
    setPending(true);
    setMessage(null);
    try {
      setMessage({ tone: "ok", text: await action() });
    } catch (error) {
      setMessage({ tone: "err", text: error instanceof Error ? error.message : "Request failed" });
    } finally {
      setPending(false);
    }
  }

  return { pending, message, run };
}

async function clearProvider(
  provider: string,
  label: string,
  reload: () => Promise<void>,
  form: { run: (action: () => Promise<string>) => Promise<void> },
) {
  if (!window.confirm(`Remove saved ${label} credentials from this server? This does not change your ${label} account.`)) {
    return;
  }
  await form.run(async () => {
    await api(`/api/setup/${provider}/credentials`, { method: "DELETE" });
    await reload();
    return `${label} credentials removed from this server.`;
  });
}

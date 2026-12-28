import { Button, Card, Flex, Heading, Text } from "@radix-ui/themes";
import { useEffect, useState } from "react";
import { api } from "./api";
import type { Provider } from "./types";
import { PROVIDER_NAME } from "./ui";

type Answer = "remove" | "keep";
type CleanUp = {
  playlist_id: string; name: string; mirror: boolean; revision: string; answer: Answer | null;
  gone_from: Provider[]; still_on: Provider[]; songs: string[];
};

type ByHand = {
  playlist_id: string; name: string; provider: Provider; url: string; songs: string[]; left: boolean;
};

const SHOWN = 8;
const count = (songs: number) => songs === 1 ? "1 song" : `${songs.toLocaleString()} songs`;
const names = (services: Provider[]) =>
  services.map(service => PROVIDER_NAME[service]).join(services.length > 2 ? ", " : " and ");

function outcome({ answer, mirror, songs, still_on }: CleanUp) {
  if (answer === "remove") return `the next sync takes ${count(songs.length)} out everywhere.`;
  if (!mirror) return `the next sync puts ${count(songs.length)} back.`;
  return `${count(songs.length)} ${songs.length === 1 ? "stays" : "stay"} on ${names(still_on)}.`;
}

function Songs({ songs }: { songs: string[] }) {
  const [all, setAll] = useState(false);
  return <>
    <Text size="2" asChild><ul style={{ margin: 0, paddingInlineStart: 20 }}>
      {(all ? songs : songs.slice(0, SHOWN)).map((song, i) => <li key={i}>{song}</li>)}
    </ul></Text>
    {songs.length > SHOWN && !all && <div>
      <Button variant="ghost" onClick={() => setAll(true)}>Show all {songs.length.toLocaleString()}</Button>
    </div>}
  </>;
}

/**
 * What a sync can't settle: removals that are too many to pass on without asking, or that only the owner can
 * make.
 */
export function CleanUps({ hidden, onWaiting }: { hidden: boolean; onWaiting: (cards: number) => void }) {
  const [cards, setCards] = useState<CleanUp[]>([]);
  const [byHand, setByHand] = useState<ByHand[]>([]);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    api<{ cards: CleanUp[]; by_hand?: ByHand[] }>("/api/clean-ups", { signal: controller.signal })
      .then(result => { setCards(result.cards); setByHand(result.by_hand ?? []); })
      .catch(() => { if (!controller.signal.aborted) setError("Couldn’t load some of your cards. Reload the page."); });
    return () => controller.abort();
  }, []);

  async function save(path: string, body: object, next: { cards?: CleanUp[]; byHand?: ByHand[] }) {
    setSaving(true);
    setError("");
    const now = { cards, byHand, ...next };
    try {
      await api(`/api/${path}`, { method: "POST", body: JSON.stringify(body) });
      setCards(now.cards);
      setByHand(now.byHand);
      onWaiting(now.cards.filter(card => !card.answer).length + now.byHand.filter(card => !card.left).length
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t save your answer.");
    } finally {
      // Undo appears where the buttons were. A second tap must not take the answer back.
      window.setTimeout(() => setSaving(false), 700);
    }
  }

  const answer = (card: CleanUp, value: Answer | null) => save(
    `clean-ups/${encodeURIComponent(card.playlist_id)}`, { revision: card.revision, answer: value },
    { cards: cards.map(old => old === card ? { ...card, answer: value } : old) },
  );
  const leave = (card: ByHand, left: boolean) => save(
    `clean-ups/${encodeURIComponent(card.playlist_id)}/${card.provider}`, { leave: left, songs: card.songs },
    { byHand: byHand.map(old => old === card ? { ...card, left } : old) },
  );

  if (hidden) return null;
  return <>
    {error && <Text size="2" color="red" role="alert">{error}</Text>}
    {cards.map(card => <Card key={card.playlist_id} size="3" asChild>
      <article aria-label={`Clean-up of ${card.name}`}>
        {card.answer ? <Flex align="center" justify="between" gap="3">
          <Text size="2" role="status"><strong>{card.name}:</strong> {outcome(card)}</Text>
          <Button variant="soft" color="gray" disabled={saving} onClick={() => answer(card, null)}>Undo</Button>
        </Flex> : <Flex direction="column" gap="3">
          <Heading as="h2" size="4">Take {count(card.songs.length)} out of {card.name} everywhere?</Heading>
          <Text size="2" color="gray">
            {card.songs.length === 1 ? "It is" : "They are"} gone from {names(card.gone_from) || "one service"}, but
            still on {names(card.still_on) || "another"}. That is more than the sync takes out without asking.
          </Text>
          <Songs songs={card.songs} />
          <Flex gap="3" wrap="wrap">
            <Button size="3" disabled={saving} onClick={() => answer(card, "remove")}>Take them out</Button>
            <Button size="3" variant="soft" color="gray" disabled={saving} onClick={() => answer(card, "keep")}>
              {card.mirror ? "Keep them" : "Put them back"}
            </Button>
          </Flex>
        </Flex>}
      </article>
    </Card>)}
    {byHand.map(card => {
      const service = PROVIDER_NAME[card.provider], one = card.songs.length === 1;
      return <Card key={`${card.playlist_id} ${card.provider}`} size="3" asChild>
        <article aria-label={`${card.name} on ${service}`}>
          {card.left ? <Flex align="center" justify="between" gap="3">
            <Text size="2" role="status">
              <strong>{card.name}:</strong> {count(card.songs.length)} {one ? "stays" : "stay"} on {service}.
            </Text>
            <Button variant="soft" color="gray" disabled={saving} onClick={() => leave(card, false)}>Undo</Button>
          </Flex> : <Flex direction="column" gap="3">
            <Heading as="h2" size="4">Take {count(card.songs.length)} off {card.name} yourself</Heading>
            <Text size="2" color="gray">
              {service} doesn’t let the app remove {one ? "this one" : "these"}. Once {one ? "it is" : "they are"} gone
              there, the next sync clears this card.
            </Text>
            <Songs songs={card.songs} />
            <Flex gap="3" wrap="wrap">
              <Button size="3" asChild>
                <a href={card.url} target="_blank" rel="noopener noreferrer">Open in {service}</a>
              </Button>
              <Button size="3" variant="soft" color="gray" disabled={saving} onClick={() => leave(card, true)}>
                Leave {one ? "it" : "them"} there
              </Button>
            </Flex>
          </Flex>}
        </article>
      </Card>;
    })}
  </>;
}

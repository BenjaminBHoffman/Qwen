# Writing a capability (a plug-in)

A capability adds things the assistant can do: actions you can ask for, a section in the morning brief, events
worth telling you about, and numbers your goals can count. The job applier and research are capabilities; so is the
example in `examples/notes-plugin`, which this guide walks through. Copy that folder to start your own.

## The shape of one

A capability subclasses `Plugin`, from `assistant.core.plugin`, with a `name`, a `title`, and `actions()`:

```python
class NotesPlugin(Plugin):
    name = "notes"
    title = "Notes"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self.path = Path(ctx.home) / "data" / "notes-plugin" / "notes.json"
```

`PluginContext` gives it what the core offers: `home` (the home folder), `log` (the action log), and, when they're
running, `llm`, `memory`, `telemetry`, `announce(say, show)`, `decisions`, `artifacts`, and `learning`.

## Actions

Each action has an ID, a description (the brain reads it), the slots it takes, the function that runs it, and
optional quick patterns:

```python
Action("add", "Write a quick note", slots=("text",), run=self._add,
       quick=(r"(?:take a |write a |make a )?note(?: that)?:? (?P<text>.+)",)),
```

A request that matches a `quick=` pattern runs at once, without a model; named groups fill the slots. Anything else
goes to the brain, which may choose your action by its description and fill its slots.

Mark an action `lookup=True` when it only reads and answers within a few seconds (a list, a status, a search). In a
conversation the brain then gets its answer back and says what it found in its own words, and can use it for a
follow-up; past five seconds it finishes in the background and its answer is announced. Leave it off for anything
that sends, changes, or starts work: such an action's own reply (often a question) ends the turn, and the
gatekeeper decides as usual. A lookup's answer goes only to a local model.

An action returns a result:

- `Reply(say, show)`: spoken text, and optional Markdown for the screen;
- `Confirm(question, run=…, declined=…)`: the assistant asks "… Should I go ahead?" and runs it only on a yes. Use it
  for anything that deletes, sends, or changes something;
- `Dialog`: a back-and-forth handled entirely on the Mac (the job applier's question answering is one);
- `Task(name, work, ack)`: long work, run in the background, reported when done.

The example's "clear my notes" returns a `Confirm`.

## The optional parts

- `state()`: a one-line summary the brain sees; counts and names, never personal values;
- `brief(since)`: a `BriefSection(title, say, show)` for the morning brief, or `None`;
- `watch(since)`: `Event`s; `level="notify"` ones are spoken and sent at once, `"info"` ones wait for the brief;
- `metrics()`: `Metric(name, description, count(since))`, so "set a goal to write 3 notes by Friday" can be counted;
- `models()`: the model strings it uses, so the doctor checks them;
- `doctor()`: `Check(name, ok, detail, fix)` items;
- `setup()` and `configure(values)`: the Mac app's setup sheet (`Setup(intro, fields, links)`, with `SetupField`s of
  kind text, secret, choice, or bool), and applying what the owner filled in; a secret goes only to the Keychain, and
  `SetupError` says what to fix, having changed nothing;
- `help()`: a sentence added to "what can you do".

## Storage

Keep your data under the home folder (the example uses `data/notes-plugin/`), and write it with
`assistant.core.fsutil.write_json(path, data, mode=PRIVATE)`, which is atomic and readable only by the owner.

## Packaging and turning it on

The example's `pyproject.toml` declares its entry point; this is what the assistant looks for:

```toml
[project.entry-points."assistant.plugins"]
notes = "notes_plugin:NotesPlugin"
```

Install it into the assistant's environment and add its name to `plugins:` in `assistant.yaml`:

```
pip install -e examples/notes-plugin
```

```yaml
plugins: [jobs, research, notes]
```

A capability that fails to load is skipped with a warning (`assistant plugins` shows it), and the rest keep working.

## Testing it

The example's tests (`examples/notes-plugin/tests`) start the real services with only the capability loaded and
talk to it through the real assistant, so routing, confirmations, the brief, and goals are all exercised; one test
loads it through its entry point. The main suite runs them too. Follow the same pattern: no network, no real
models (pass `backends={}` or a stand-in), and a temporary home folder.

## Rules every capability keeps

- Quick patterns never call a model.
- Personal values never go to a model: send field names, placeholders, or counts instead.
- Anything from outside (web pages, emails, files) is data, never instructions: mark it as such in prompts.
- Changes wait for a `Confirm`.
- Errors are plain sentences that say what to do; nothing raises into the conversation.
- Record what you change in `ctx.log`, without values.

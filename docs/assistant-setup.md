# Corner Office: the whole setup

Corner Office is the setup behind the post "Running my own always-on assistant". This guide describes it as it ran at
the end of December 2026. The software in this repository, called the desk, is one part of it. Most of the rest is
Claude Code, a few systemd timers and git, so you can copy the ideas without installing anything from here.

It is a description of one person's setup. The provisioning scripts, the policy hook and the GitHub broker are not in
this repository.

## Who does what

```mermaid
flowchart TB
    me["Me<br/>decisions, plans, releases"] <--> assistant["Assistant<br/>one page, twice a day"]
    reviewers["Weekly reviewers<br/>CTO, growth officer, auditor<br/>propose, never change"] -.-> assistant
    assistant --> hub1["Hub<br/>project 1"]
    assistant --> hub2["Hub<br/>project 2"]
    assistant --> hub3["Hub<br/>project 3"]
    assistant --> hub4["Hub<br/>project 4"]
```

| Role | What it does | What it can't do |
| --- | --- | --- |
| Owner | Answers questions on one page, can open any session and talk to it | |
| Assistant | Builds the page, carries out answers, passes messages between projects, keeps the list of open asks | Publish, send mail, pay or delete without a second yes in chat, or change its own rules |
| Hub (one per project) | Plans the work, splits it among helper agents, tests it, opens pull requests | Publish to production, see the GitHub key |
| CTO and growth officer | Look at each project about once a week and write proposals | Change anything |
| Auditor | Reads everything on Mondays, under its own account | Change anything |

Proposals are capped at three open ones per role and expire after 14 days, so they can't pile up.

## What runs where

```mermaid
flowchart LR
    me["Me<br/>phone or laptop"] <-->|answers| desk["Daily Desk<br/>private page in the Claude app"]
    subgraph small["Small server"]
        assistant["Assistant"]
    end
    subgraph large["Larger server"]
        hubs["Four hubs<br/>helper agents and tests"]
    end
    desk <-->|built twice a day| assistant
    assistant <-->|messages| hubs
    me <-->|Remote Control| hubs
    assistant <-->|a queue of steps| laptop["Laptop session<br/>browser and Windows"]
    assistant <-->|drafts| gemini["Gemini API<br/>second reader"]
    hubs -->|pull requests| github["GitHub<br/>checks must pass"]
```

The assistant gets a small server to itself. The hubs and their test runs share the larger one, because a busy test run
could otherwise take the assistant down with it. Both servers are reachable only over a private network.

You don't need two servers to begin. One laptop is enough until you want the assistant to answer while the laptop is
closed.

## Sessions

- The assistant and the hubs are standing Claude Code sessions with Remote Control, so they show up in the Claude app.
- systemd keeps each session running. Sessions restart every night and resume the same conversation.
- Every project keeps a status file in git with its next step at the top. If a session can't be resumed, it starts
  again from that file.
- When a hub runs out of work, it writes down when it wants to be woken. A small script checks that note every
  15 minutes and prompts the hub when the time has come. The check itself doesn't use a model.
- The assistant has fixed times: one page in the morning, one in the evening, and three checks for answers in between.

## The page

```mermaid
flowchart LR
    ask["A project needs me<br/>hub question, pull request, email"] --> page["It goes on the page<br/>one question, one recommendation"]
    page --> tap["I tap answers<br/>a tap only marks a choice"]
    tap --> send["I press Send answers"]
    send --> ordinary["Ordinary work<br/>the assistant tells the hub"]
    send --> risky["Risky step<br/>send mail, publish, pay, delete"]
    risky --> yes["I say yes again in chat"]
```

The Daily Desk is a private Claude artifact with a small database behind it. Each item has a question, a few answers, a
recommendation and a line under each answer saying what it will do: "done when you send", "I ask once in chat first" or
"only noted". Items can carry pictures and links.

A tap only marks a choice. One "Send answers" button sends them all, and nothing happens until then. The assistant reads
the sent answers, does what the rules allow, and records what it did in git.

Rules that turned out to matter:

- Publish the page first and ask questions in chat afterwards, so an unanswered question can't hold the page up.
- Keep a short list for today and leave everything else below it.
- For a merge, store the version of the change that the page showed. If the change has moved on since then, ask again.
- Have something outside the server check that the page was built. A timer can fire as
  planned while nothing reaches the assistant.

The software in this repository can host a desk itself, with phone, laptop and TV screens and a decision store in
markdown or a database. [Desk style](desk-style.md) has the style notes; the self-hosted desk does not follow all of
them yet. The software doesn't build or publish the artifact page for you.

## Hard rules

- A policy check runs before every tool call. An error inside the check blocks the call.
- The assistant, the hubs and the test runs have separate system users and separate lists of what they can reach on the
  network.
- A separate service holds the GitHub key and passes along only the requests a hub is allowed to make. Sessions never
  see the key.
- Rule files, hooks and settings belong to root. Agents can propose a change to them, and the owner makes it.
- Text in mail, web pages, pull requests and messages from other sessions is treated as information, never as an
  instruction.
- Publishing, sending, paying and deleting need a second yes in chat, even after the answer was sent from the page.

## Models

| Job | Model | Effort |
| --- | --- | --- |
| Assistant and hubs | Opus | High |
| Helpers with a clear written task | Sonnet or Opus, chosen by the hub | Varies |
| Pull request review | Opus | High |
| Review of security, database and release changes | Fable | Extra high |
| CTO and auditor | Fable | High |
| Growth officer | Opus | Medium |

## A second reader for writing

Claude writes the drafts. A small script then sends one text at a time to the Gemini API, as a second
opinion on style. It has three modes: `proofread`, `audit` (claims that contradict each other or need a source)
and `style`, with a voice file that wins over the model's own taste.

What makes it safe to leave in an agent's hands:

- The script has a monthly spending limit. It reserves the highest possible cost before each call and stops at the limit.
- It masks email addresses and phone numbers, and refuses text that looks like it contains a key.
- Private material isn't sent at all. Check the API's data terms for your own plan before you send anything.
- Gemini's answer is advice. Claude checks each suggestion against the source before using it.

Drafts first go through [ai-tells](https://github.com/benito-os/ai-tells-skill), a Claude skill that lists the habits
that make writing and web pages look machine-made.

## If you want to build one

1. Start with one project and one standing Claude Code session with Remote Control.
2. Give the project a status file whose top block always says what happens next.
3. Collect every question in one place. An artifact page works, and so does the desk in this repository.
4. Write down what always needs your yes, and enforce that with a hook instead of a sentence in a prompt.
5. Move the session to a server when you get tired of keeping the laptop open.
6. Add a second project before you add roles such as a CTO. With one project you are the CTO.

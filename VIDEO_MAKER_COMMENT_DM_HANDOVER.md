# video-maker: send the comment DMs

**For:** whoever changes video-maker. Assumes you know that repo and not
socialq.

**Ask:** pass one extra argument, `comment_dm`, when enqueueing explainer
videos, so that viewers who comment the keyword get the free scan by DM.

socialq's side is live and was tested end to end on 2026-12-26: a real comment
was answered with a button DM and a public "check your DMs" reply, with nobody
running anything. This was written without access to video-maker's code, so
where the change goes is yours to decide.

## 1. What happens

1. The video says "Comment RULES and I'll send you a free scan".
2. A viewer comments `rules`.
3. Within about 6 minutes socialq sends them a DM with a button to the scan,
   then replies publicly under their comment.

video-maker does not read comments, send DMs or write the public reply. It
only supplies the settings, per post.

## 2. Upgrade socialq to 0.4.0

It is on the branch `build/socialq-v1`, not on `main`:

```bash
pip install --force-reinstall --no-cache-dir \
  "git+https://github.com/habeebsl/socialq@build/socialq-v1"
python -c "from importlib.metadata import version; print(version('socialq'))"
```

The second command must print `0.4.0`. Update video-maker's requirements or
lockfile too. Older versions reject `button`, or `comment_dm` altogether.

## 3. Pass the settings

```python
sq.enqueue(
    ...,                                  # everything you pass today
    comment_dm={
        "keyword": "RULES",
        "message": "Hey! 👋 Here's the free scan you asked for.",
        "button": "Get my free scan",
        "link": "https://<scan url>?utm_source=instagram&utm_campaign=<video id>",
    },
)
```

| field | rules |
|---|---|
| `keyword` | One uppercase word, 2 to 8 letters A-Z. Viewers can type it in any case, anywhere in the comment, but must spell it exactly. |
| `message` | Up to 640 characters with a button. Line breaks and emoji work; bold and other formatting do not. |
| `button` | Optional label, up to 20 characters. Opens `link`. |
| `link` | An `https` URL with no spaces. |

Meta's docs suggest buttons may not show on Instagram in a desktop browser. To
cover that, put `{link}` in `message`; socialq replaces it with the address.
Without a `button`, `{link}` is required.

Bad settings raise `ValidationError` from `enqueue`, before anything is saved.
Let it fail. Do not catch it and enqueue without the DM: the video would
promise something that never arrives.

## 4. Four things to get right

1. **One source for the keyword.** The script, captions, on-screen text and
   `comment_dm` must all use the same configured value. If the video says RULES
   and the settings say SCAN, nobody gets a DM and nothing reports an error.
2. **Settings are configuration, never model output.** That covers the keyword,
   message, button and link. These go to real people from the brand's account.
3. **Pass `comment_dm` on every enqueue of that video, re-runs included.**
   Enqueueing the same `(project, pipeline, external_id)` again does not post
   twice, but it does replace `comment_dm`. Leaving it out **turns the DMs off**.
4. **Only @deployedunsafe can send DMs.** The account named `johnsecurity`
   (@patc.hjohn) has no comments token. Do not send it a video that promises a
   DM until it has one.

Videos that do not ask for a comment should not pass `comment_dm`.

## 5. Useful to know

- Each person gets one DM per video, however often they comment.
- Comments are checked for 30 days after a video is published.
- It applies to Instagram posts only, not stories. TikTok ignores it, so a
  video also going to TikTok should not promise a DM there.
- To change the wording or link later, enqueue again with new settings. To stop
  the DMs, enqueue again with `comment_dm=None`. No socialq deploy is needed.
- Adding settings to a video that is already out also answers people who
  commented the keyword in the past 7 days.

## 6. Tests

- An explainer video's `enqueue` call includes `comment_dm`.
- Its keyword is the one used in the script and captions.
- Re-running the same video passes the same `comment_dm`.
- Other videos do not pass it.
- The configured settings pass socialq's own check, which needs no database:

```python
from socialq.comments import check_config
assert check_config(settings) is None     # otherwise returns the reason
```

## 7. Before the first explainer goes out

**Needed from the owner:** the real scan URL, and approval of the wording in §3.

Then publish **one** explainer and hold the rest:

1. Comment the keyword from a normal account, not @deployedunsafe.
2. Within about 6 minutes, check for the DM (look in Message requests too),
   the button opening the right page, and the public reply.
3. Over the next day, compare the keyword comments on the post with the DMs
   sent. Instagram did not return 20 of 158 older comments to socialq, for a
   reason still unknown, and a comment it does not return gets no DM.

If no DM arrives, first check that the post was enqueued with `comment_dm`, then
the logs of the `comments` service on Railway.

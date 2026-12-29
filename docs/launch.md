# Blood Anything in 30 seconds

Two numbers can agree while a port writes the wrong answer. Try the [offline demo](../README.md#try-the-offline-demo) to see how this happens. Both the original and the broken port paint the digits 38. The second one swaps red and blue.

1. Compare the two return values. Both are 38.
2. Inspect byte 72. The red channel should be 255. The port wrote 0.
3. Isolate one pixel and save the case. Apply the fix. Every byte should agree.
4. Run the [reproduction script](../scripts/pixelmatch.py) to compile the two ports locally.

The demo uses a real Pixelmatch 8 oracle and two Blood WebAssembly modules. The [full results](evidence.md) include an acceleration, an unprofitable port and an inconclusive boundary change.

## Sharing the experiment

Share [the repository](https://github.com/nazeeh111/blood-anything) or download the [1280 × 640 preview](assets/social.png). To rebuild the card, run `resvg docs/assets/social.svg docs/assets/social.png`. The [performance charts](../scripts/art.py) use the published samples. See [credits](../THIRD_PARTY.md) for licenses.

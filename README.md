# MatrixZero

A Matrix client for the M5Stack Cardputer Zero, made by z3r0c1ph3r. It draws straight to the 320×170 panel and runs on the 46-key keyboard.

It signs in with a password, keeps the session, syncs rooms, direct messages and invites, and reads and sends messages in encrypted rooms. You can reply, edit, delete, react, pin rooms, search, take and send photos, record and send voice messages, and view images and play audio.

## Install

From the CardputerZero Store, search for **MatrixZero** or the share code `MTRX`.

To build the package yourself on the Cardputer (Python 3.13, aarch64):

```sh
git clone https://github.com/CardputerZero/AppBuilder.git ~/AppBuilder
~/AppBuilder/scripts/pack-deb.sh . --output-dir dist
sudo apt install ./dist/matrixzero_1.0.1-1_arm64.deb
```

`packaging/build.sh` downloads matrix-nio, vodozemac and pycryptodome into `build/vendor`. Debian supplies everything else.

## Sign in

Homeserver can be `matrix.org` or a full `https://` URL. The client checks `/.well-known/matrix/client` first.

The account needs a password. If the homeserver only allows single sign-on, set a password in another client first.

## Keys

| Where | Keys |
|---|---|
| Everywhere | `f` `z` `x` `c` move up, left, down and right. `fn+h` shows help. Hold esc to quit. |
| Bottom row | `4` Menu, `5` Pin, `6` Find, `7` Help, `8` Settings |
| In a room | `5` reacts, `6` replies. `r` reply, `e` edit, `d` delete, `a` react |
| Messages | Enter on `<image>` shows it, on `<audio>` plays it. Up at the top loads older messages. Down past the last one starts typing. |
| Camera and voice | Menu → Take a photo or Voice message. Enter takes or sends, esc discards. |
| Writing | sym types the blue symbols, enter sends, esc cancels. 4–8 type numbers. |

In the composer, `/me`, `/join`, `/invite`, `/nick` and `/leave` work too.

## Encryption

The first login creates a device named **Cardputer Zero**.

- To verify it, open Settings → Verify, or start a verification from Element or FluffyChat. Compare the emoji on both screens.
- To read messages from before this device existed, open Settings → Recovery key once and type your recovery key. This signs the device and restores your key backup.

Your session, keys and saved messages stay in `~/.local/share/matrixzero/` and are not world-readable.

## Develop

```sh
python3 -m unittest discover -s tests
python3 -m matrixzero --demo chat --shot /tmp/chat.png
```

`--demo` does not touch the network.

## License

GPL-3.0-only. See `LICENSE`.

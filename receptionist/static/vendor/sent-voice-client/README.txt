Browser bundle of @sentdm/voice-client 0.3.0

The admin page uses this SDK for the Call from your browser card. The files are vendored so the page
loads no code from a CDN and works offline from the app itself.

sent-voice-client.js   Entry module of the SDK, about 70 KB. The page imports it when Call is clicked.
index.js               A small chunk that the other two files share.
sinch-rtc.js           The calling engine of the SDK, about 700 KB. The SDK loads it on its first register().
sw.js                  The service worker of the SDK. The app serves it at /sw.js, as the SDK expects.
LICENSE                Apache-2.0 licence of @sentdm/voice-client.
THIRD_PARTY_LICENSES.txt  Licences of the packages that the bundle contains.

The files were built from the npm package, not edited by hand:

  mkdir build && cd build && npm init -y && npm install @sentdm/voice-client@0.3.0
  bun build node_modules/@sentdm/voice-client/index.mjs --minify --target browser --format esm \
    --splitting --outdir ../receptionist/static/vendor/sent-voice-client \
    --entry-naming sent-voice-client.js --chunk-naming '[name].js'
  cp node_modules/@sentdm/voice-client/sw.js ../receptionist/static/vendor/sent-voice-client/sw.js

To upgrade, change the version in both commands and check the Call from your browser card by hand.

import { pathToFileURL } from "node:url";
import { MAX_SOURCE_BYTES } from "../../apps/api/src/runner-exchange";
import { type DockerCommandRunner, runDecoderPreflight } from "./runtime-preflight";

export async function runPreflightCli(
  argv: string[],
  write: (line: string) => void,
  runner?: DockerCommandRunner,
  signal?: AbortSignal,
): Promise<0 | 2> {
  if (argv.length === 1 && (argv[0] === "--help" || argv[0] === "-h")) {
    write(
      "Usage: npm run decoder:preflight -- --image sha256:<64 lowercase hex>\n" +
        "       npm run decoder:preflight -- --max-upload-bytes <decimal bytes>\n" +
        "Controller mode requires a trusted local image with /bin/sh and cat, and no declared volumes.\n" +
        "Source profile mode checks byte limits without Docker. Decoder isolation remains unqualified.",
    );
    return 0;
  }
  if (argv[0] === "--max-upload-bytes") {
    const requested = Number(argv[1]);
    const valid =
      argv.length === 2 && Number.isSafeInteger(requested) && requested > 0 && String(requested) === argv[1];
    let reason: string | undefined = "invalid_arguments";
    if (valid) reason = requested > MAX_SOURCE_BYTES ? "upload_limit_exceeds_transport" : undefined;
    write(
      JSON.stringify({
        schemaVersion: 1,
        phase: "source-profile-preflight",
        verdict: reason ? "unsupported" : "preflight_passed",
        decoderIsolationQualified: false,
        maxSourceBytes: MAX_SOURCE_BYTES,
        requestedMaxUploadBytes: valid ? requested : undefined,
        reasonCodes: reason ? [reason] : [],
      }),
    );
    return reason ? 2 : 0;
  }
  const image = argv.length === 2 && argv[0] === "--image" ? argv[1] : "";
  const report = await runDecoderPreflight({ image, runner, signal });
  write(JSON.stringify(report));
  return report.verdict === "preflight_passed" ? 0 : 2;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  process.on("SIGINT", cancel);
  process.on("SIGTERM", cancel);
  try {
    process.exitCode = await runPreflightCli(
      process.argv.slice(2),
      (line) => console.log(line),
      undefined,
      controller.signal,
    );
  } finally {
    process.removeListener("SIGINT", cancel);
    process.removeListener("SIGTERM", cancel);
  }
}

import { ok, rejects } from "node:assert/strict";
import { AnalysisRunnerError } from "../../apps/api/src/analysis-client";
import { createIsolatedMediaExecutor } from "../../apps/api/src/isolated-media";
import { type MediaAnalysisResult, UnsupportedMediaError } from "../../apps/api/src/media";
import { ProbeRunnerError } from "../../apps/api/src/probe-client";
import { editPlanSchema, type MediaMetadata } from "../../packages/domain/src/index";

const [, , socketRoot, source, invalidSource, overAudioBudget, outputDir, output, planJson] = process.argv;
if (
  !socketRoot ||
  !source ||
  !invalidSource ||
  !overAudioBudget ||
  !outputDir ||
  !output ||
  !planJson ||
  process.argv.length !== 9
)
  throw new Error("Expected socket root, three sources, two output paths and a render plan");

const plan = editPlanSchema.parse(JSON.parse(planJson));
const executeMedia = createIsolatedMediaExecutor(socketRoot);
const metadata = await executeMedia<MediaMetadata>({ operation: "probe", source });
await rejects(() => executeMedia({ operation: "probe", source: invalidSource }), UnsupportedMediaError);
const admissionDeadline = AbortSignal.timeout(20_000);
await rejects(
  () => executeMedia({ operation: "probe", source: overAudioBudget }, admissionDeadline),
  ProbeRunnerError,
);
await rejects(
  () => executeMedia({ operation: "analyze", source: overAudioBudget, outputDir }, admissionDeadline),
  AnalysisRunnerError,
);
ok(!admissionDeadline.aborted, "Audio budget checks must reject before the smoke deadline");
const analysis = await executeMedia<MediaAnalysisResult>({ operation: "analyze", source, outputDir });
const render = await executeMedia<MediaMetadata>({ operation: "render", source, output, plan });
console.log(JSON.stringify({ metadata, analysis, render }));

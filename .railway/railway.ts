// Optional settings import: link the EXISTING Railway project before applying.
// Dashboard-only deployment also works; the root Dockerfile is auto-detected.
import { defineRailway, project, service } from "railway/iac";

export default defineRailway((ctx) => {
  const app = service("clinical-trial-matcher", {
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    start: "python serve.py",
    healthcheck: "/health/ready",
    healthcheckTimeout: 300,
    replicas: 1,
  });
  return project(ctx.projectName, {
    variables: { managed: false },
    resources: [app],
  });
});

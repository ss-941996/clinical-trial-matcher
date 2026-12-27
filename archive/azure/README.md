# Retired Azure deployment

These are historical templates, deployment scripts and Azure-specific tests.
They are retained for reference and are not called by active GitHub workflows.
Their original relative paths assume the former repository layout; use Git
history if you need to restore the complete Azure deployment.

The supported hosted deployment is now the root Dockerfile on Railway.
See [Railway setup](../../demo/RAILWAY.md). Local Docker Compose and data
refresh tools remain available. No existing Azure resources are deleted by
this migration; stopping any old resources is a separate owner action.

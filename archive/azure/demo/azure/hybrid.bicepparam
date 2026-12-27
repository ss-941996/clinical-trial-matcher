using 'main.bicep'

param pipeline = 'hybrid'
param appImage = readEnvironmentVariable('TRIAL_DEPLOY_APP_IMAGE')
param indexImage = readEnvironmentVariable('TRIAL_DEPLOY_INDEX_IMAGE')
param location = readEnvironmentVariable('TRIAL_DEPLOY_LOCATION')
param name = readEnvironmentVariable('TRIAL_DEPLOY_APP_NAME')
param reviewOn = readEnvironmentVariable('TRIAL_DEPLOY_REVIEW_ON')
param ghcrUsername = readEnvironmentVariable('TRIAL_DEPLOY_GHCR_USER', '')
param ghcrToken = readEnvironmentVariable('TRIAL_DEPLOY_GHCR_TOKEN', '')

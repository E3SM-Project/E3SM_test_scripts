#!/bin/bash -xe

# boiler: every script must have these three lines
export SCRIPTROOT=$( cd "$( dirname "${BASH_SOURCE[0]}" )" && cd .. && pwd )
export CIME_MACHINE=pm-cpu
export SCREAM_MACHINE=$CIME_MACHINE
source $SCRIPTROOT/util/setup_common.sh

# Feed test jobs into the debug queue as slots free up instead of regular
$THROTTLED_RUNSCRIPT -t e3sm_integration --batch-build --compiler=intel -O master --baseline-compare

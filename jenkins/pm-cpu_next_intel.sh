#!/bin/bash -xe

# boiler: every script must have these three lines
export SCRIPTROOT=$( cd "$( dirname "${BASH_SOURCE[0]}" )" && cd .. && pwd )
export CIME_MACHINE=pm-cpu
export SCREAM_MACHINE=$CIME_MACHINE
source $SCRIPTROOT/util/setup_common.sh

# Build in successive debug jobs, submit tests to regular and move them to
# debug as slots free up (--batch-build is only used if the debug builds fall back)
$MOVER_RUNSCRIPT -t e3sm_integration --batch-build --compiler=intel -O master --baseline-compare
